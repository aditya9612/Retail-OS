import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO, StringIO
import re
import secrets
from typing import Any, Union, Optional
from xml.sax.saxutils import escape

from fastapi import status
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.core.exceptions import (
    AppException,
    ConflictException,
    NotFoundException,
)
from app.core.security import (
    enforce_single_store_access,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.coupon import Coupon, CouponRedemption
from app.models.customer import Customer
from app.models.order import Order
from app.models.store import Store
from app.repositories.coupon_repo import CouponRepository
from app.schemas.coupon import (
    ApplicableCouponItem,
    ApplicableCouponsResponse,
    BulkGenerateCouponsRequest,
    BulkGenerateCouponsResponse,
    CouponCreate,
    CouponRedemptionEmptyResponse,
    CouponResponse,
    CouponUpdate,
    validate_discount_type_value,
)
from app.schemas.customer import validate_phone_number
from app.services.excel_export_service import ExcelExportService


class CouponService:

    def __init__(self, db):
        self.db = db
        self.repo = CouponRepository(db)

    def create_coupon(
        self,
        tenant_id: int,
        data: CouponCreate,
        user=None,
    ) -> Coupon:
        code = data.code.strip().upper()

        existing_coupon = self.repo.get_by_code(
            code,
            tenant_id,
        )

        if existing_coupon:
            raise ConflictException(
                "Coupon code already exists"
            )

        store_id = data.store_id
        if user is not None:
            store_id = resolve_authorized_store_id(
                self.db,
                user,
                data.store_id,
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create coupon for another store",
                not_found_msg="Store not found",
            )

        coupon = Coupon(
            tenant_id=tenant_id,
            code=code,
            description=data.description.strip(),
            discount_type=data.discount_type,
            discount_value=data.discount_value,
            minimum_order_amount=data.minimum_order_amount,
            maximum_discount=data.maximum_discount,
            usage_limit=data.usage_limit,
            used_count=0,
            usage_limit_per_customer=data.usage_limit_per_customer,
            applicable_categories=data.applicable_categories,
            applicable_products=data.applicable_products,
            store_id=store_id,
            first_order_only=data.first_order_only or False,
            is_deleted=False,
            start_date=data.start_date,
            end_date=data.end_date,
            is_active=True,
        )

        return self.repo.create(coupon)

    def list_coupons(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: Optional[int] = None,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
        user=None,
    ) -> list[Coupon]:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view coupons for another store",
            )
        skip = (page - 1) * page_size if page_size else 0
        coupons = self.repo.list_coupons(
            tenant_id=tenant_id,
            skip=skip,
            limit=page_size,
            is_active=is_active,
            search=search,
            store_id=store_id,
        )

        if not coupons:
            raise NotFoundException(
                "No coupons found"
            )

        return coupons

    def get_coupon(
        self,
        tenant_id: int,
        coupon_id: int,
        user=None,
    ) -> Coupon:
        coupon = self.repo.get_by_id(
            coupon_id,
            tenant_id,
        )

        if not coupon:
            raise NotFoundException(
                "Coupon not found"
            )

        if user is not None:
            enforce_single_store_access(
                self.db,
                user,
                coupon.store_id,
                cross_store_msg="Access denied: coupon belongs to another store",
                not_found_msg="Coupon not found",
            )

        return coupon

    def update_coupon(
        self,
        tenant_id: int,
        coupon_id: int,
        data: CouponUpdate,
        user=None,
    ) -> Coupon:
        coupon = self.get_coupon(
            tenant_id,
            coupon_id,
            user=user,
        )

        update_data = data.model_dump(
            exclude_unset=True
        )

        if not update_data:
            raise AppException(
                "At least one field is required for update"
            )

        if user is not None and "store_id" in update_data:
            update_data["store_id"] = resolve_authorized_store_id(
                self.db,
                user,
                update_data["store_id"],
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot move coupon to another store",
                not_found_msg="Store not found",
            )

        final_start_date = update_data.get(
            "start_date",
            coupon.start_date,
        )

        final_end_date = update_data.get(
            "end_date",
            coupon.end_date,
        )

        if "discount_type" in update_data:
            try:
                update_data["discount_type"] = validate_discount_type_value(
                    update_data["discount_type"],
                    required=True,
                )
            except ValueError as exc:
                raise AppException(
                    str(exc),
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                ) from exc

        final_discount_type = update_data.get(
            "discount_type",
            coupon.discount_type,
        )

        final_discount_value = update_data.get(
            "discount_value",
            coupon.discount_value,
        )

        final_usage_limit = update_data.get(
            "usage_limit",
            coupon.usage_limit,
        )

        if "start_date" in update_data and final_start_date < date.today():
            raise AppException(
               "Start date cannot be in the past"
            )

        if final_end_date < final_start_date:
            raise AppException(
                "End date must be on or after start date"
            )

        if final_discount_type not in (
            "percentage",
            "fixed",
        ):
            raise AppException(
                "discount_type must be either 'percentage' or 'fixed'",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        if final_discount_type == "percentage":
            if final_discount_value < Decimal("1"):
                raise AppException(
                    "Percentage discount must be greater than or equal to 1",
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )
            if final_discount_value > Decimal("100"):
                raise AppException(
                    "Percentage discount cannot be greater than 100",
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

        if final_usage_limit < coupon.used_count:
            raise AppException(
                f"Usage limit cannot be less than used count ({coupon.used_count})"
            )

        final_maximum_discount = update_data.get(
           "maximum_discount",
            coupon.maximum_discount,
        )

        if (
            final_maximum_discount is not None
            and final_discount_type == "percentage"
            and final_maximum_discount <= 0
        ):
            raise AppException(
                 "Maximum discount must be greater than 0"
            )

        switching_to_fixed = (
            "discount_type" in update_data
            and final_discount_type == "fixed"
            and coupon.discount_type != "fixed"
            and "maximum_discount" not in update_data
        )

        for key, value in update_data.items():
            if key == "description" and isinstance(value, str):
                value = value.strip()
            if key == "code" and isinstance(value, str):
                value = value.strip().upper()
            setattr(
               coupon,
               key,
               value,
            )

        if switching_to_fixed:
            coupon.maximum_discount = None

        return self.repo.update(coupon)

    def delete_coupon(
        self,
        tenant_id: int,
        coupon_id: int,
        user=None,
    ):
        coupon = self.get_coupon(
            tenant_id,
            coupon_id,
            user=user,
        )

        used_count = coupon.used_count
        self.repo.delete(coupon)

        if used_count > 0:
            return {
                "message": "Coupon has been used in past orders; it has been deactivated and archived safely.",
                "coupon_id": coupon_id,
            }

        return {
            "message": "Coupon deleted successfully",
            "coupon_id": coupon_id,
        }

    def update_coupon_status(
        self,
        tenant_id: int,
        coupon_id: int,
        is_active: bool,
        user=None,
    ):
        coupon = self.get_coupon(
            tenant_id,
            coupon_id,
            user=user,
        )

        if coupon.is_active == is_active:
            raise AppException(
                f"Coupon is already {'active' if is_active else 'inactive'}"
            )

        coupon.is_active = is_active
        return self.repo.update_status(coupon)

    @staticmethod
    def _normalize_phone_core(phone: Optional[str]) -> Optional[str]:
        if phone is None:
            return None
        cleaned = phone.strip()
        if cleaned.startswith("+91") and len(cleaned) == 13:
            return cleaned[3:]
        return cleaned

    def _resolve_and_validate_customer_store(
        self,
        tenant_id: int,
        customer_id: Optional[int] = None,
        customer_phone: Optional[str] = None,
        store_id: Optional[int] = None,
    ) -> tuple[Optional[int], Optional[str]]:
        """Validate tenant store ownership, phone format, and customer_id/phone consistency."""
        if store_id is not None:
            if isinstance(store_id, bool) or not isinstance(store_id, int) or store_id <= 0:
                raise AppException("Store ID must be a positive integer", status_code=422)
            store = (
                self.db.query(Store)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not store:
                raise NotFoundException(f"Store with ID {store_id} not found")
            if not store.is_active:
                raise AppException("Store is inactive", status_code=422)

        normalized_phone: Optional[str] = None
        if customer_phone is not None:
            try:
                normalized_phone = validate_phone_number(customer_phone)
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc

        resolved_customer_id = customer_id
        if customer_id is not None:
            if isinstance(customer_id, bool) or not isinstance(customer_id, int) or customer_id <= 0:
                raise AppException("Customer ID must be a positive integer", status_code=422)
            customer = (
                self.db.query(Customer)
                .filter(Customer.id == customer_id, Customer.tenant_id == tenant_id)
                .first()
            )
            if not customer:
                raise NotFoundException(f"Customer with ID {customer_id} not found")
            if (customer.status or "").lower() == "inactive":
                raise AppException("Customer account is inactive", status_code=422)

            if normalized_phone is not None:
                if self._normalize_phone_core(normalized_phone) != self._normalize_phone_core(customer.phone):
                    raise AppException(
                        "Customer phone number does not match the customer record",
                        status_code=422,
                    )
                normalized_phone = customer.phone
            else:
                normalized_phone = customer.phone
        elif normalized_phone is not None:
            core = self._normalize_phone_core(normalized_phone)
            candidates = [core, f"+91{core}"] if core and len(core) == 10 else [normalized_phone]
            matched_customer = (
                self.db.query(Customer)
                .filter(Customer.tenant_id == tenant_id, Customer.phone.in_(candidates))
                .first()
            )
            if matched_customer:
                if (matched_customer.status or "").lower() == "inactive":
                    raise AppException("Customer account is inactive", status_code=422)
                resolved_customer_id = matched_customer.id
                normalized_phone = matched_customer.phone

        return resolved_customer_id, normalized_phone

    def get_valid_coupon(
        self,
        tenant_id: int,
        coupon_code: str,
        order_amount: Decimal,
        customer_id: Optional[int] = None,
        customer_phone: Optional[str] = None,
        store_id: Optional[int] = None,
    ) -> Coupon:
        customer_id, customer_phone = self._resolve_and_validate_customer_store(
            tenant_id=tenant_id,
            customer_id=customer_id,
            customer_phone=customer_phone,
            store_id=store_id,
        )

        code = coupon_code.strip().upper()

        coupon = self.repo.get_by_code(
            code,
            tenant_id,
        )

        if not coupon:
            raise NotFoundException(
                "Coupon not found"
            )

        today = date.today()

        if not coupon.is_active:
            raise AppException(
                "Coupon is inactive"
            )

        if today < coupon.start_date:
            raise AppException(
                "Coupon is not active yet"
            )

        if today > coupon.end_date:
            raise AppException(
                "Coupon expired"
            )

        if order_amount < coupon.minimum_order_amount:
            raise AppException(
                f"Minimum order amount is {coupon.minimum_order_amount}"
            )

        if coupon.used_count >= coupon.usage_limit:
            raise AppException(
                "Coupon usage limit exceeded"
            )

        # Check store restriction if configured
        if coupon.store_id is not None and store_id is not None and coupon.store_id != store_id:
            raise AppException(
                "Coupon is not valid for this store"
            )

        # Check per-customer usage limit
        if coupon.usage_limit_per_customer is not None and (customer_id is not None or customer_phone is not None):
            cust_used = self.repo.count_customer_redemptions(
                tenant_id=tenant_id,
                coupon_id=coupon.id,
                customer_id=customer_id,
                customer_phone=customer_phone,
            )
            if cust_used >= coupon.usage_limit_per_customer:
                raise AppException(
                    f"Coupon usage limit of {coupon.usage_limit_per_customer} exceeded for this customer"
                )

        # Check first-order-only restriction
        if coupon.first_order_only and customer_id is not None:
            existing_orders = (
                self.db.query(Order)
                .filter(
                    Order.tenant_id == tenant_id,
                    Order.customer_id == customer_id,
                    Order.status.in_(["completed", "delivered", "paid"]),
                )
                .count()
            )
            if existing_orders > 0:
                raise AppException(
                    "Coupon is only valid on your first order"
                )

        return coupon

    def validate_coupon(
        self,
        tenant_id: int,
        coupon_code: str,
        order_amount: Decimal,
        customer_id: Optional[int] = None,
        customer_phone: Optional[str] = None,
        store_id: Optional[int] = None,
        user=None,
    ):
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot validate coupon for another store",
            )
        self.get_valid_coupon(
            tenant_id=tenant_id,
            coupon_code=coupon_code,
            order_amount=order_amount,
            customer_id=customer_id,
            customer_phone=customer_phone,
            store_id=store_id,
        )

        return {
            "valid": True,
            "message": "Coupon is valid",
        }

    def apply_coupon(
        self,
        tenant_id: int,
        coupon_code: str,
        order_amount: Decimal,
        customer_id: Optional[int] = None,
        customer_phone: Optional[str] = None,
        store_id: Optional[int] = None,
        order_id: Optional[int] = None,
        record_redemption: bool = False,
        user=None,
    ):
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot apply coupon for another store",
            )
        coupon = self.get_valid_coupon(
            tenant_id=tenant_id,
            coupon_code=coupon_code,
            order_amount=order_amount,
            customer_id=customer_id,
            customer_phone=customer_phone,
            store_id=store_id,
        )

        if coupon.discount_type == "fixed":
            discount = coupon.discount_value
        else:
            discount = (
                order_amount
                * coupon.discount_value
                / Decimal("100")
            )

        if (
            coupon.maximum_discount is not None
            and discount > coupon.maximum_discount
        ):
            discount = coupon.maximum_discount

        discount = min(
            discount,
            order_amount,
        )
        
        final_amount = max(
            Decimal("0.00"),
            order_amount - discount,
        )

        # Record redemption if explicitly requested or linked to an order
        if record_redemption:
            redemption = CouponRedemption(
                tenant_id=tenant_id,
                coupon_id=coupon.id,
                order_id=order_id,
                customer_id=customer_id,
                customer_phone=customer_phone,
                discount_amount=discount,
                order_amount=order_amount,
                redeemed_at=datetime.utcnow(),
            )
            self.repo.create_redemption(redemption)
            coupon.used_count += 1
            self.repo.update(coupon)

        return {
            "coupon_code": coupon.code,
            "original_amount": float(round(order_amount, 2)),
            "discount_amount": float(round(discount, 2)),
            "final_amount": float(round(final_amount, 2)),
            "message": "Coupon applied successfully",
        }

    def get_active_coupons(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ):
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view active coupons for another store",
            )
        coupons = self.repo.get_active_coupons(
            tenant_id,
            store_id=store_id,
        )

        if not coupons:
            raise NotFoundException(
                "No active coupons found"
            )

        return coupons

    def get_expired_coupons(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ):
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view expired coupons for another store",
            )
        coupons = self.repo.get_expired_coupons(
            tenant_id,
            store_id=store_id,
        )

        if not coupons:
            raise NotFoundException(
                "No expired coupons found"
            )

        return coupons

    def get_coupon_stats(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ):
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view coupon stats for another store",
            )
        today = date.today()
        coupons = self.repo.list_all_for_stats(
            tenant_id,
            store_id=store_id,
        )

        total = len(coupons)

        active = sum(
            1
            for coupon in coupons
            if (
                coupon.is_active
                and coupon.start_date <= today
                and coupon.end_date >= today
            )
        )

        expired = sum(
            1
            for coupon in coupons
            if coupon.end_date < today
        )

        inactive = sum(
            1
            for coupon in coupons
            if not coupon.is_active
        )

        scheduled = sum(
            1
            for coupon in coupons
            if (
                coupon.is_active
                and coupon.start_date > today
            )
        )

        total_used = sum(
            coupon.used_count
            for coupon in coupons
        )

        return {
            "total_coupons": total,
            "active_coupons": active,
            "expired_coupons": expired,
            "inactive_coupons": inactive,
            "scheduled_coupons": scheduled,
            "total_used": total_used,
        }

    def _build_coupon_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> dict[str, int]:
        stats = self.get_coupon_stats(tenant_id, store_id=store_id)
        return {
            "total": stats["total_coupons"],
            "active": stats["active_coupons"],
            "expired": stats["expired_coupons"],
            "inactive": stats["inactive_coupons"],
            "scheduled": stats["scheduled_coupons"],
        }

    def list_coupons_with_counts(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: Optional[int] = None,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
        user=None,
    ) -> dict:
        from app.utils.pagination import compute_total_pages
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view coupons for another store",
            )
        skip = (page - 1) * page_size if page_size else 0
        coupons = self.repo.list_coupons(
            tenant_id=tenant_id,
            skip=skip,
            limit=page_size,
            is_active=is_active,
            search=search,
            store_id=store_id,
        )
        all_filtered = self.repo.list_coupons(
            tenant_id=tenant_id,
            skip=0,
            limit=None,
            is_active=is_active,
            search=search,
            store_id=store_id,
        )
        total = len(all_filtered)
        eff_size = page_size if page_size else total
        total_pages = compute_total_pages(total, page_size) if page_size else (1 if total > 0 else 0)
        return {
            "success": True,
            "message": "Coupons retrieved successfully" if coupons else "No coupons found",
            "items": coupons,
            "total": total,
            "page": page,
            "page_size": eff_size,
            "total_pages": total_pages,
            "counts": self._build_coupon_counts(tenant_id, store_id=store_id),
        }

    def get_active_coupons_with_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ) -> dict:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view active coupons for another store",
            )
        coupons = self.repo.get_active_coupons(tenant_id, store_id=store_id)
        total = len(coupons)
        return {
            "success": True,
            "message": "Active coupons retrieved successfully" if coupons else "No active coupons found",
            "items": coupons,
            "total": total,
            "page": 1,
            "page_size": total,
            "total_pages": 1 if total > 0 else 0,
            "counts": self._build_coupon_counts(tenant_id, store_id=store_id),
        }

    def get_expired_coupons_with_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ) -> dict:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view expired coupons for another store",
            )
        coupons = self.repo.get_expired_coupons(tenant_id, store_id=store_id)
        total = len(coupons)
        return {
            "success": True,
            "message": "Expired coupons retrieved successfully" if coupons else "No expired coupons found",
            "items": coupons,
            "total": total,
            "page": 1,
            "page_size": total,
            "total_pages": 1 if total > 0 else 0,
            "counts": self._build_coupon_counts(tenant_id, store_id=store_id),
        }

    # -------------------------------------------------------------
    # NEW ENTERPRISE APIS
    # -------------------------------------------------------------
    def list_redemptions(
        self,
        tenant_id: int,
        coupon_id: int,
        page: int = 1,
        page_size: int = 20,
        store_id: Optional[int] = None,
        user=None,
    ) -> Union[list[CouponRedemption], CouponRedemptionEmptyResponse]:
        # Ensure coupon exists & belongs to accessible store
        self.get_coupon(tenant_id, coupon_id, user=user)
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view coupon redemptions for another store",
            )
        skip = (page - 1) * page_size
        redemptions = self.repo.list_redemptions(
            tenant_id=tenant_id,
            coupon_id=coupon_id,
            skip=skip,
            limit=page_size,
            store_id=store_id,
        )
        if not redemptions:
            return CouponRedemptionEmptyResponse(
                success=True,
                message="No redemptions found for this coupon",
                data=[],
            )
        return redemptions

    def bulk_generate(
        self,
        tenant_id: int,
        data: BulkGenerateCouponsRequest,
        user=None,
    ) -> BulkGenerateCouponsResponse:
        effective_store_id = getattr(data, "store_id", None)
        if user is not None:
            effective_store_id = resolve_authorized_store_id(
                self.db,
                user,
                effective_store_id,
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot bulk generate coupons for another store",
                not_found_msg="Store not found",
            )
        prefix = data.prefix.strip().upper()
        coupons_to_create = []

        for i in range(data.count):
            # Ensure generated code has letters and digits for validator regex compatibility
            suffix_hex = secrets.token_hex(3).upper()  # 6 chars alphanumeric
            unique_code = f"{prefix}{suffix_hex}"

            # Check collision
            while self.repo.get_by_code(unique_code, tenant_id) or any(c.code == unique_code for c in coupons_to_create):
                suffix_hex = secrets.token_hex(3).upper()
                unique_code = f"{prefix}{suffix_hex}"

            cpn = Coupon(
                tenant_id=tenant_id,
                code=unique_code,
                description=f"{data.description} (#{i+1})",
                discount_type=data.discount_type,
                discount_value=data.discount_value,
                minimum_order_amount=data.minimum_order_amount,
                maximum_discount=data.maximum_discount,
                usage_limit=data.usage_limit,
                used_count=0,
                usage_limit_per_customer=data.usage_limit_per_customer,
                store_id=effective_store_id,
                start_date=data.start_date,
                end_date=data.end_date,
                is_active=True,
                is_deleted=False,
            )
            coupons_to_create.append(cpn)

        created_coupons = self.repo.bulk_create(coupons_to_create)
        return BulkGenerateCouponsResponse(
            success=True,
            message=f"Successfully generated {len(created_coupons)} unique voucher codes",
            generated_count=len(created_coupons),
            coupons=[CouponResponse.model_validate(c) for c in created_coupons],
        )

    _EXPORT_ALLOWED_FORMATS = {"excel", "csv", "pdf"}
    _EXPORT_ALLOWED_STATUSES = {"all", "active", "expired", "inactive", "scheduled"}
    _EXPORT_HEADERS = [
        "Coupon Code",
        "Description",
        "Discount Type",
        "Discount Value",
        "Min Order (Rs)",
        "Max Discount (Rs)",
        "Usage Limit",
        "Used Count",
        "Per Customer Limit",
        "Start Date",
        "End Date",
        "Status",
    ]
    _IST = timezone(timedelta(hours=5, minutes=30))
    _GENERATED_DESC_SUFFIX_RE = re.compile(r"\s+\(#\d+\)$")

    @classmethod
    def _ist_now(cls) -> datetime:
        return datetime.now(cls._IST)

    @staticmethod
    def _resolve_coupon_status_label(coupon: Coupon, today: date) -> str:
        """Compute display status consistent with export status filters."""
        if coupon.end_date < today:
            return "Expired"
        if not coupon.is_active:
            return "Inactive"
        if coupon.start_date > today:
            return "Scheduled"
        return "Active"

    @staticmethod
    def _sanitize_csv_cell(value: Any) -> Any:
        """Neutralize CSV formula injection and strip null bytes."""
        from app.core.export_utils import sanitize_csv_cell
        if isinstance(value, str):
            value = value.replace("\x00", "")
        return sanitize_csv_cell(value)

    @classmethod
    def _validate_export_params(
        cls,
        format: Any,
        status_filter: Any,
    ) -> tuple[str, Optional[str]]:
        if not isinstance(format, str):
            raise AppException("Export format must be a string", status_code=422)
        f_clean = format.strip().lower()
        if not f_clean:
            raise AppException("Export format cannot be empty or whitespace", status_code=422)
        if f_clean not in cls._EXPORT_ALLOWED_FORMATS:
            raise AppException(
                f"Unsupported format: '{format}'. Supported formats are: excel, csv, pdf",
                status_code=422,
            )

        normalized_status: Optional[str] = None
        if status_filter is not None:
            if not isinstance(status_filter, str):
                raise AppException("Status filter must be a string", status_code=422)
            s_clean = status_filter.strip().lower()
            if not s_clean:
                raise AppException("Status filter cannot be empty or whitespace", status_code=422)
            if s_clean not in cls._EXPORT_ALLOWED_STATUSES:
                raise AppException(
                    f"Invalid status: '{status_filter}'. Allowed statuses are: active, expired, inactive, scheduled, all",
                    status_code=422,
                )
            normalized_status = None if s_clean == "all" else s_clean

        return f_clean, normalized_status

    @classmethod
    def _clean_excel_description(cls, description: Optional[str]) -> str:
        """Strip only the trailing bulk-generated ' (#number)' suffix for Excel."""
        if not description:
            return ""
        cleaned = str(description).replace("\x00", "").rstrip()
        cleaned = cls._GENERATED_DESC_SUFFIX_RE.sub("", cleaned).rstrip()
        return cleaned

    def _build_export_rows(
        self,
        coupons: list[Coupon],
        today: date,
        *,
        clean_description_suffix: bool = False,
        empty_desc: str = "-",
    ) -> list[list[Any]]:
        rows: list[list[Any]] = []
        for c in coupons:
            if c.discount_type == "fixed":
                max_discount_val: Any = "N/A"
            elif c.maximum_discount is not None:
                max_discount_val = float(c.maximum_discount)
            else:
                max_discount_val = "No Limit"

            per_customer_val: Any = (
                c.usage_limit_per_customer if c.usage_limit_per_customer is not None else "Unlimited"
            )
            raw_desc = str(c.description).replace("\x00", "") if c.description is not None else ""
            if clean_description_suffix:
                desc_val = self._clean_excel_description(raw_desc) or empty_desc
            else:
                desc_val = raw_desc or empty_desc

            code_val = str(c.code).replace("\x00", "") if c.code is not None else ""
            rows.append([
                code_val,
                desc_val,
                c.discount_type.title(),
                float(c.discount_value),
                float(c.minimum_order_amount),
                max_discount_val,
                c.usage_limit,
                c.used_count,
                per_customer_val,
                c.start_date.isoformat(),
                c.end_date.isoformat(),
                self._resolve_coupon_status_label(c, today),
            ])
        return rows

    def export_coupons(
        self,
        tenant_id: int,
        status: Optional[str] = None,
        format: str = "excel",
        store_id: Optional[int] = None,
        user=None,
    ) -> tuple[BytesIO, str, str]:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot export coupons for another store",
            )
        f_clean, normalized_status = self._validate_export_params(format, status)
        now_ist = self._ist_now()
        today = now_ist.date()

        from app.services.document_settings_service import DocumentSettingsService
        from app.services.document_renderer_service import DocumentRenderer

        coupons = self.repo.get_for_export(tenant_id, status=normalized_status, store_id=store_id)
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        store_name = "All Stores"
        if store_id is not None:
            from app.models.store import Store
            st_obj = self.db.query(Store.name).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            if st_obj and st_obj[0]:
                store_name = st_obj[0]

        export_meta = {
            "Status Filter": normalized_status.upper() if normalized_status else "ALL",
            "Store": store_name,
            "Store ID": str(store_id) if store_id else "All Stores",
            "Total Coupons": len(coupons),
            "Exported At": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
        }

        if f_clean == "excel":
            excel_rows = self._build_export_rows(
                coupons,
                today,
                clean_description_suffix=True,
                empty_desc="",
            )
            output = ExcelExportService().export_to_stream(
                sheet_title="Coupons",
                headers=self._EXPORT_HEADERS,
                rows=excel_rows,
                branding=branding,
                metadata=export_meta,
            )
            return (
                output,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "coupons.xlsx",
            )

        if f_clean == "csv":
            from app.core.export_utils import build_csv_bytes

            csv_rows = self._build_export_rows(
                coupons,
                today,
                clean_description_suffix=False,
                empty_desc="",
            )
            csv_bytes = build_csv_bytes(
                headers=self._EXPORT_HEADERS,
                rows=csv_rows,
                branding=None,
                title=None,
                metadata=None,
            )
            bytes_output = BytesIO(csv_bytes)
            bytes_output.seek(0)
            return (
                bytes_output,
                "text/csv; charset=utf-8",
                "coupons.csv",
            )

        # Isolated A4 Landscape PDF export for Coupons via DocumentRenderer
        pdf_rows = self._build_export_rows(
            coupons,
            today,
            clean_description_suffix=False,
            empty_desc="-",
        )
        status_labels = [self._resolve_coupon_status_label(c, today) for c in coupons]
        act_cnt = status_labels.count("Active")
        sch_cnt = status_labels.count("Scheduled")
        exp_cnt = status_labels.count("Expired")
        inact_cnt = status_labels.count("Inactive")
        kpis = [
            {"label": "Total Coupons", "value": len(coupons), "icon": "box", "tint": "blue"},
            {"label": "Active", "value": act_cnt, "icon": "layers", "tint": "green"},
            {"label": "Scheduled", "value": sch_cnt, "icon": "alert", "tint": "orange"},
            {"label": "Expired / Inactive", "value": exp_cnt + inact_cnt, "icon": "chart", "tint": "purple"},
        ]
        key_takeaways = [
            f"{act_cnt} active and {sch_cnt} scheduled promotional coupons out of {len(coupons)} total.",
            f"{exp_cnt + inact_cnt} coupons are currently expired or inactive.",
        ]
        generated_by = (
            getattr(user, "full_name", None)
            or getattr(user, "email", None)
            or "Administrator"
        )
        pdf_bytes = DocumentRenderer().render_coupons_report_pdf(
            report_title="Coupons & Promotional Vouchers Report",
            subtitle="Discount Campaigns, Validity Windows & Redemption Tracking",
            headers=self._EXPORT_HEADERS,
            rows=pdf_rows,
            kpis=kpis,
            status_filter=export_meta["Status Filter"],
            store_name=store_name,
            total_coupons=len(coupons),
            exported_at=export_meta["Exported At"],
            branding=branding,
            notes=["Includes store-specific and tenant-wide promo codes."] if pdf_rows else ["No coupon records found matching the selected filters."],
            key_takeaways=key_takeaways,
            generated_by=str(generated_by),
        )
        buffer = BytesIO(pdf_bytes)
        buffer.seek(0)
        return (
            buffer,
            "application/pdf",
            "coupons.pdf",
        )

    def get_applicable_coupons(
        self,
        tenant_id: int,
        order_amount: Decimal,
        customer_id: Optional[int] = None,
        customer_phone: Optional[str] = None,
        store_id: Optional[int] = None,
        user=None,
    ) -> ApplicableCouponsResponse:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view applicable coupons for another store",
            )
        customer_id, customer_phone = self._resolve_and_validate_customer_store(
            tenant_id=tenant_id,
            customer_id=customer_id,
            customer_phone=customer_phone,
            store_id=store_id,
        )
        active_coupons = self.repo.get_active_coupons(tenant_id)
        applicable_list: list[ApplicableCouponItem] = []
        locked_list: list[ApplicableCouponItem] = []

        for c in active_coupons:
            # Check store
            if c.store_id is not None and store_id is not None and c.store_id != store_id:
                continue

            # Check usage limit
            if c.used_count >= c.usage_limit:
                continue

            # Check per-customer limit
            if c.usage_limit_per_customer is not None and (customer_id is not None or customer_phone is not None):
                cust_used = self.repo.count_customer_redemptions(tenant_id, c.id, customer_id, customer_phone)
                if cust_used >= c.usage_limit_per_customer:
                    continue

            resp_item = CouponResponse.model_validate(c)

            if order_amount >= c.minimum_order_amount:
                # Calculate discount
                if c.discount_type == "fixed":
                    disc = min(c.discount_value, order_amount)
                else:
                    disc = (order_amount * c.discount_value) / Decimal("100")
                    if c.maximum_discount is not None:
                        disc = min(disc, c.maximum_discount)
                    disc = min(disc, order_amount)
                fin = max(Decimal("0.00"), order_amount - disc)

                applicable_list.append(
                    ApplicableCouponItem(
                        coupon=resp_item,
                        is_applicable=True,
                        discount_amount=float(round(disc, 2)),
                        final_amount=float(round(fin, 2)),
                        message="Coupon is ready to apply!",
                        shortfall=None,
                    )
                )
            else:
                shortfall = float(round(c.minimum_order_amount - order_amount, 2))
                disc_label = f"{c.discount_value}%" if c.discount_type == "percentage" else f"Rs. {c.discount_value}"
                locked_list.append(
                    ApplicableCouponItem(
                        coupon=resp_item,
                        is_applicable=False,
                        discount_amount=0.0,
                        final_amount=float(round(order_amount, 2)),
                        message=f"Add Rs. {shortfall:.2f} more to unlock {disc_label} discount",
                        shortfall=shortfall,
                    )
                )

        return ApplicableCouponsResponse(
            order_amount=float(round(order_amount, 2)),
            applicable_coupons=applicable_list,
            locked_coupons=locked_list,
        )
