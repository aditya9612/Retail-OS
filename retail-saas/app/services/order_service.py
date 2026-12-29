import csv
import html
import uuid
from typing import Any, Dict, List, Optional, Union
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO, StringIO
from fastapi.responses import HTMLResponse, JSONResponse, Response

from sqlalchemy import extract, func

from app.core.export_utils import build_csv_bytes, sanitize_csv_cell
from app.services.document_settings_service import DocumentSettingsService
from app.services.excel_export_service import ExcelExportService
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.exceptions import (
    AppException,
    ForbiddenException,
    NotFoundException,
    ConflictException,
)
from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.customer import (
    Customer,
    CustomerFeedback,
    CustomerWallet,
    WalletTransaction,
    LoyaltyPoint,
    CustomerCommunication,
    CustomerReferral,
    CustomerNote,
)
from app.models.inventory import Inventory
from app.models.invoice import Invoice
from app.models.store import Store
from app.models.user import User
from app.models.coupon import Coupon
from app.models.order import Order, OrderTracking
from app.models.order_item import OrderItem
from app.models.order_return import OrderReturn
from app.models.order_item_batch_allocation import OrderItemBatchAllocation
from app.models.product import Product
from app.utils.validators import validate_quantity_for_uom
from app.models.product_batch import ProductBatch
from app.models.product_variant import ProductVariant
from app.models.delivery import Delivery
from app.repositories.order_repo import OrderRepository
from app.repositories.order_item_batch_allocation_repo import OrderItemBatchAllocationRepository
from app.repositories.customer_repo import get_customers_for_export
from app.schemas.order import OrderCreate, OrderItemCreate, OrderUpdate, OrderResponse, POSCheckoutRequest, POSPaymentData, OrderReceiptResponse, OrderThermalMode
from app.services.inventory_service import InventoryService
from app.services.batch_allocation_service import BatchAllocationService, InsufficientStockException
from app.utils.constants import OrderStatus, StockMovementType

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle


class OrderService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = OrderRepository(db)
        self.inventory_service = InventoryService(db)
        self.batch_allocation_service = BatchAllocationService(db)
        self.batch_allocation_repo = OrderItemBatchAllocationRepository(db)

    def _is_batch_managed(
        self, product: Product, store_id: int, variant_id: int | None = None
    ) -> bool:
        return bool(getattr(product, "track_batch", False))

    def _generate_order_number(
        self,
        tenant_id: Optional[int] = None,
        store_id: Optional[int] = None,
        pos_id: Optional[int] = None,
    ) -> str:
        if tenant_id:
            try:
                from app.services.document_number_service import DocumentNumberService
                return DocumentNumberService(self.db).generate_order_number(
                    tenant_id=tenant_id, store_id=store_id, pos_id=pos_id
                )
            except Exception:
                pass
        return f"ORD-{uuid.uuid4().hex[:8].upper()}"

    def _get_store(
        self,
        tenant_id: int,
        store_id: int,
    ) -> Store:

        store = (
            self.db.query(Store)
            .filter(
                Store.id == store_id,
                Store.tenant_id == tenant_id,
            )
            .first()
        )

        if not store:
            raise NotFoundException(f"Store {store_id} not found")

        return store

    def _get_customer(
        self,
        tenant_id: int,
        customer_id: int,
    ) -> Customer:

        customer = (
            self.db.query(Customer)
            .filter(
                Customer.id == customer_id,
                Customer.tenant_id == tenant_id,
            )
            .first()
        )

        if not customer:
            raise NotFoundException(
                f"Customer {customer_id} not found"
            )

        return customer

    def _get_coupon(
        self,
        tenant_id: int,
        coupon_code: str,
    ) -> Coupon:

        code = coupon_code.strip().upper()

        coupon = (
            self.db.query(Coupon)
            .filter(
                Coupon.code == code,
                Coupon.tenant_id == tenant_id,
            )
            .first()
        )

        if not coupon:
            raise NotFoundException("Coupon not found")

        return coupon

    def _validate_coupon(
        self,
        tenant_id: int,
        coupon_code: str,
        order_amount: Decimal,
    ) -> Coupon:

        coupon = self._get_coupon(
            tenant_id,
            coupon_code,
        )

        today = date.today()

        if not coupon.is_active:
            raise AppException("Coupon is inactive")

        if today < coupon.start_date:
            raise AppException("Coupon is not started yet")

        if today > coupon.end_date:
            raise AppException("Coupon expired")

        if order_amount < coupon.minimum_order_amount:
            raise AppException(
                f"Minimum order amount is "
                f"{coupon.minimum_order_amount}"
            )

        if coupon.used_count >= coupon.usage_limit:
            raise AppException("Coupon usage limit exceeded")

        if coupon.discount_type not in (
            "percentage",
            "fixed",
        ):
            raise AppException(
                "Invalid coupon discount type"
            )

        if coupon.discount_value <= 0:
            raise AppException(
                "Coupon discount value must be greater than 0"
            )

        return coupon

    def _calculate_coupon_discount(
        self,
        coupon: Coupon,
        order_amount: Decimal,
    ) -> Decimal:

        if order_amount <= 0:
            return Decimal("0.00")

        if coupon.discount_type == "percentage":

            discount = (
                order_amount
                * coupon.discount_value
                / Decimal("100")
            ).quantize(
                Decimal("0.01")
            )

            if coupon.maximum_discount is not None:
                discount = min(
                    discount,
                    coupon.maximum_discount,
                )

        elif coupon.discount_type == "fixed":

            discount = coupon.discount_value

            if coupon.maximum_discount is not None:
                discount = min(
                    discount,
                    coupon.maximum_discount,
                )

        else:
            raise AppException(
                "Invalid coupon discount type"
            )

        return min(
            discount,
            order_amount,
        ).quantize(
            Decimal("0.01")
        )

    def _calculate_item_totals(
        self,
        product: Product,
        item: OrderItemCreate,
        same_state: bool = True,
        variant: Optional[ProductVariant] = None,
    ) -> OrderItem:

        if item.unit_price is not None:
            unit_price = item.unit_price
        elif variant is not None and variant.selling_price is not None:
            unit_price = variant.selling_price
        else:
            unit_price = product.selling_price

        gross_amount = (
            unit_price * item.quantity
        )

        if item.discount > gross_amount:
            raise AppException(
                f"Discount for product {product.id} "
                f"cannot be greater than item amount "
                f"{gross_amount}"
            )

        from app.utils.gst_engine import calculate_line_tax, resolve_gst_rate

        gst_rate = resolve_gst_rate(self.db, product.tenant_id, product)
        tax = calculate_line_tax(
            quantity=Decimal(str(item.quantity)),
            unit_price=unit_price,
            discount=item.discount,
            gst_rate=gst_rate,
            same_state=same_state,
        )

        variant_val = item.variant
        variant_id = getattr(item, "variant_id", None)
        if not variant_val and variant_id:
            pv = (
                self.db.query(ProductVariant)
                .filter(
                    ProductVariant.id == variant_id,
                    ProductVariant.tenant_id == product.tenant_id,
                )
                .first()
            )
            if pv and pv.variant_name:
                variant_val = pv.variant_name

        return OrderItem(
            product_id=product.id,
            product_name=product.name,
            sku=product.sku,
            quantity=item.quantity,
            unit_price=unit_price,
            discount=item.discount,
            tax_rate=tax["gst_rate"],
            tax_amount=tax["gst_amount"],
            total_amount=tax["total_amount"],
            cgst_amount=tax["cgst_amount"],
            sgst_amount=tax["sgst_amount"],
            igst_amount=tax["igst_amount"],
            variant=variant_val,
            variant_id=variant_id,
            _variant_col=variant_val,
        )

    def _calculate_order_discount(
        self,
        subtotal: Decimal,
        discount_percentage: Decimal,
    ) -> Decimal:

        if discount_percentage < 0:
            raise AppException(
                "Discount percentage cannot be negative"
            )

        if discount_percentage > 100:
            raise AppException(
                "Discount percentage cannot be greater than 100"
            )

        discount_amount = (
            subtotal
            * discount_percentage
            / Decimal("100")
        ).quantize(
            Decimal("0.01")
        )

        return min(
            discount_amount,
            subtotal,
        )

    def _recalculate_order(
        self,
        order: Order,
    ) -> None:

        subtotal = sum(
            (
                item.unit_price * item.quantity
                - item.discount
                for item in order.items
            ),
            Decimal("0.00"),
        ).quantize(
            Decimal("0.01")
        )

        tax_amount = sum(
            (
                item.tax_amount
                for item in order.items
            ),
            Decimal("0.00"),
        ).quantize(
            Decimal("0.01")
        )

        if order.discount_amount < 0:
            raise AppException(
                "Order discount cannot be negative"
            )

        if order.discount_amount > subtotal:
            raise AppException(
                "Order discount cannot be greater "
                "than order subtotal"
            )

        cgst_amount = sum(
            (
                getattr(item, "cgst_amount", Decimal("0.00")) or Decimal("0.00")
                for item in order.items
            ),
            Decimal("0.00"),
        ).quantize(
            Decimal("0.01")
        )

        sgst_amount = sum(
            (
                getattr(item, "sgst_amount", Decimal("0.00")) or Decimal("0.00")
                for item in order.items
            ),
            Decimal("0.00"),
        ).quantize(
            Decimal("0.01")
        )

        igst_amount = sum(
            (
                getattr(item, "igst_amount", Decimal("0.00")) or Decimal("0.00")
                for item in order.items
            ),
            Decimal("0.00"),
        ).quantize(
            Decimal("0.01")
        )

        order.subtotal = subtotal
        order.tax_amount = tax_amount
        order.cgst_amount = cgst_amount
        order.sgst_amount = sgst_amount
        order.igst_amount = igst_amount

        raw_total = (
            subtotal
            + tax_amount
            - order.discount_amount
        ).quantize(
            Decimal("0.01")
        )

        if raw_total < 0:
            raw_total = Decimal("0.00")

        order.total_amount = raw_total
        order.round_off = (round(raw_total) - raw_total).quantize(Decimal("0.01"))

    def create_order(
        self,
        tenant_id: int,
        user_id: int,
        data: OrderCreate,
        commit: bool = True,
    ) -> Order:

        user = (
            self.db.query(User)
            .filter(
                User.id == user_id,
                User.tenant_id == tenant_id,
            )
            .first()
        )
        if not user:
            raise ForbiddenException("Access denied: user context required")

        data.store_id = resolve_authorized_store_id(
            self.db,
            user,
            data.store_id,
            allow_tenant_default=False,
            missing_store_msg="Access denied: user has no assigned store",
            cross_store_msg="Access denied: cannot create order for another store",
            not_found_msg="Store not found",
        )

        self._get_store(
            tenant_id,
            data.store_id,
        )

        if data.customer_id is not None:
            self._get_customer(
                tenant_id,
                data.customer_id,
            )

        delivery_pincode = getattr(data, "delivery_pincode", None)
        if not delivery_pincode and data.delivery_address:
            import re
            match = re.search(r"\b([1-9]\d{5})\b", data.delivery_address)
            if match:
                delivery_pincode = match.group(1)

        initial_delivery_status = getattr(data, "delivery_status", None)
        if not initial_delivery_status and (data.order_type == "ecommerce" or data.delivery_address):
            initial_delivery_status = "pending"

        order = Order(
            tenant_id=tenant_id,
            store_id=data.store_id,
            customer_id=data.customer_id,
            user_id=user_id,
            order_number=self._generate_order_number(
                tenant_id=tenant_id, store_id=data.store_id
            ),
            order_type=data.order_type,
            status=OrderStatus.DRAFT.value,
            coupon_code=data.coupon_code,
            payment_method=data.payment_method,
            discount_amount=Decimal("0.00"),
            delivery_address=data.delivery_address,
            delivery_pincode=delivery_pincode,
            delivery_status=initial_delivery_status,
            notes=data.notes,
        )

        same_state = getattr(data, "same_state", True)

        for item_data in data.items:

            product = (
                self.db.query(Product)
                .filter(
                    Product.id == item_data.product_id,
                    Product.tenant_id == tenant_id,
                )
                .first()
            )

            if not product:
                raise NotFoundException(
                    f"Product {item_data.product_id} not found"
                )

            if hasattr(product, "is_active") and not product.is_active:
                raise AppException(f"Product {product.id} is inactive")

            try:
                validated_qty = validate_quantity_for_uom(
                    item_data.quantity,
                    unit=getattr(product, "unit", "pcs"),
                    field_name=f"Quantity (product {product.id})",
                    allow_zero=False,
                    max_decimal_places=3,
                    max_value=Decimal("10000"),
                )
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc
            item_data.quantity = validated_qty

            if (
                getattr(product, "track_expiry", False)
                and not getattr(product, "track_batch", False)
                and getattr(product, "expiry_date", None)
                and product.expiry_date < date.today()
            ):
                raise AppException(f"Product {product.id} has expired")

            variant_id = getattr(item_data, "variant_id", None)
            variant = None
            if variant_id is not None:
                variant = (
                    self.db.query(ProductVariant)
                    .filter(
                        ProductVariant.id == variant_id,
                        ProductVariant.tenant_id == tenant_id,
                    )
                    .first()
                )
                if not variant:
                    raise NotFoundException(
                        f"ProductVariant {variant_id} not found"
                    )
                if variant.product_id != product.id:
                    raise AppException(
                        f"ProductVariant {variant_id} does not belong to product {product.id}"
                    )
                if hasattr(variant, "is_active") and not variant.is_active:
                    raise AppException(f"ProductVariant {variant_id} is inactive")

            order.items.append(
                self._calculate_item_totals(
                    product,
                    item_data,
                    same_state=same_state,
                    variant=variant,
                )
            )

        subtotal = sum(
            (
                item.unit_price * item.quantity
                - item.discount
                for item in order.items
            ),
            Decimal("0.00"),
        ).quantize(
            Decimal("0.01")
        )

        if data.coupon_code:

            coupon = self._validate_coupon(
                tenant_id=tenant_id,
                coupon_code=data.coupon_code,
                order_amount=subtotal,
            )

            order.coupon_code = coupon.code
            # Draft orders do not have coupon discount applied and do not consume coupon usage.
            # Discount and usage increment are applied upon order confirmation.
            order.discount_amount = Decimal("0.00")

        else:

            order.discount_amount = (
                self._calculate_order_discount(
                    subtotal,
                    data.discount_amount,
                )
            )

        self._recalculate_order(order)

        created_order = self.repo.create(order, commit=commit)

        if data.coupon_code:
            if order.status == OrderStatus.CONFIRMED.value:
                coupon.used_count += 1
                try:
                    from app.models.coupon import CouponRedemption
                    redemption = CouponRedemption(
                        tenant_id=tenant_id,
                        coupon_id=coupon.id,
                        order_id=created_order.id,
                        customer_id=created_order.customer_id,
                        discount_amount=getattr(order, 'discount_amount', Decimal('0.00')) or Decimal('0.00'),
                        order_amount=getattr(order, 'total_amount', Decimal('0.00')) or Decimal('0.00'),
                    )
                    self.db.add(redemption)
                except Exception:
                    pass
                if commit:
                    self.db.commit()
                    self.db.refresh(created_order)
                else:
                    self.db.flush()

        if created_order.order_type == "ecommerce" or created_order.delivery_address:
            existing_delivery = (
                self.db.query(Delivery)
                .filter(
                    Delivery.tenant_id == tenant_id,
                    Delivery.order_id == created_order.id,
                )
                .first()
            )
            if not existing_delivery:
                del_status = initial_delivery_status or "pending"
                delivery = Delivery(
                    tenant_id=tenant_id,
                    order_id=created_order.id,
                    status=del_status,
                )
                self.db.add(delivery)
                created_order.delivery = delivery
                delivery_tracking = OrderTracking(
                    order_id=created_order.id,
                    status=del_status,
                    remarks=f"Delivery created with status '{del_status}'",
                )
                self.db.add(delivery_tracking)
                if commit:
                    self.db.commit()
                    self.db.refresh(created_order)
                else:
                    self.db.flush()

        for idx, it in enumerate(created_order.items):
            if not getattr(it, "_variant", None) and idx < len(data.items):
                it._variant = getattr(data.items[idx], "variant", None) or it.variant
            if not getattr(it, "_variant_col", None) and getattr(it, "_variant", None):
                it._variant_col = it._variant

        return created_order

    def get_order(
        self,
        tenant_id: int,
        order_id: int,
        user: Optional[User] = None,
    ) -> Order:

        order = self.repo.get_by_id(
            order_id,
            tenant_id,
        )

        if not order:
            raise NotFoundException(
                "Order not found"
            )

        if user is not None:
            enforce_single_store_access(
                self.db,
                user,
                order.store_id,
                cross_store_msg="Access denied: order belongs to another store",
                not_found_msg="Order not found",
            )

        return order

    @staticmethod
    def _validate_date_range(
        date_from: Optional[datetime],
        date_to: Optional[datetime],
    ) -> None:
        if date_from is not None and date_to is not None:
            df_cmp = date_from.replace(tzinfo=None) if date_from.tzinfo is not None else date_from
            dt_cmp = date_to.replace(tzinfo=None) if date_to.tzinfo is not None else date_to
            if df_cmp > dt_cmp:
                raise AppException("date_from cannot be greater than date_to", status_code=422)

    def _validate_order_filters(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        order_type: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
    ) -> tuple[Optional[str], Optional[str]]:
        if store_id is not None:
            if isinstance(store_id, bool) or not isinstance(store_id, int) or store_id <= 0:
                raise AppException("Store ID must be a positive integer", status_code=422)
            self._get_store(tenant_id, store_id)

        from app.schemas.order import VALID_ORDER_STATUSES, VALID_ORDER_TYPES

        normalized_status: Optional[str] = None
        if status is not None:
            s_clean = status.strip().lower()
            allowed_list_statuses = set(VALID_ORDER_STATUSES) | {"completed"}
            if not s_clean or s_clean not in allowed_list_statuses:
                raise AppException(
                    f"Invalid order status filter '{status}'",
                    status_code=422,
                )
            normalized_status = s_clean

        normalized_order_type: Optional[str] = None
        if order_type is not None:
            ot_clean = order_type.strip().lower()
            allowed_order_types = set(VALID_ORDER_TYPES) | {"exchange"}
            if not ot_clean or ot_clean not in allowed_order_types:
                raise AppException(
                    f"Invalid order_type filter '{order_type}'",
                    status_code=422,
                )
            normalized_order_type = ot_clean

        self._validate_date_range(date_from, date_to)
        return normalized_status, normalized_order_type

    def list_orders(
        self,
        tenant_id: int,
        store_id: int | None = None,
        status: str | None = None,
        payment_status: str | None = None,
        payment_method: str | None = None,
        customer_id: int | None = None,
        order_type: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        search: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ):

        if page < 1:
            raise AppException(
                "Page must be greater than 0"
            )

        if page_size < 1:
            raise AppException(
                "Page size must be greater than 0"
            )

        status, order_type = self._validate_order_filters(
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
        )

        skip = (
            page - 1
        ) * page_size

        return self.repo.list_orders(
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            payment_status=payment_status,
            payment_method=payment_method,
            customer_id=customer_id,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
            search=search,
            skip=skip,
            limit=page_size,
        )

    def list_orders_with_counts(
        self,
        tenant_id: int,
        store_id: int | None = None,
        status: str | None = None,
        payment_status: str | None = None,
        payment_method: str | None = None,
        customer_id: int | None = None,
        order_type: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        search: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        from app.utils.pagination import compute_total_pages
        items = self.list_orders(
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            payment_status=payment_status,
            payment_method=payment_method,
            customer_id=customer_id,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
            search=search,
            page=page,
            page_size=page_size,
        )
        total = self.repo.count_orders(
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            payment_status=payment_status,
            payment_method=payment_method,
            customer_id=customer_id,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
            search=search,
        )
        counts = self.repo.get_order_counts(tenant_id=tenant_id, store_id=store_id)
        return {
            "success": True,
            "message": "Orders retrieved successfully" if items else "No orders found",
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
            "counts": counts,
        }

    def update_order(
        self,
        tenant_id: int,
        order_id: int,
        data: OrderUpdate,
        user: Optional[User] = None,
    ) -> Order:

        order = self.get_order(
            tenant_id,
            order_id,
            user=user,
        )

        if order.status not in (
            OrderStatus.DRAFT.value,
            OrderStatus.CONFIRMED.value,
        ):
            raise AppException(
                "Order cannot be updated in current status"
            )

        update_data = data.model_dump(
            exclude_unset=True
        )

        if not update_data:
            raise AppException(
                "At least one field is required for update"
            )

        if "status" in update_data:
            requested_status = update_data["status"]
            if requested_status is not None and requested_status != order.status:
                raise AppException(
                    "Order status must be updated using the order status endpoint",
                    status_code=422,
                )
            del update_data["status"]

        items_replaced = False
        if "items" in update_data and update_data["items"] is not None:
            if order.status != OrderStatus.DRAFT.value:
                raise AppException("Line items can only be modified for draft orders")
            order.items.clear()
            same_state = True
            for item_data in data.items:
                product = (
                    self.db.query(Product)
                    .filter(
                        Product.id == item_data.product_id,
                        Product.tenant_id == tenant_id,
                    )
                    .first()
                )
                if not product:
                    raise NotFoundException(f"Product {item_data.product_id} not found")
                variant_id = getattr(item_data, "variant_id", None)
                if variant_id is not None:
                    variant = (
                        self.db.query(ProductVariant)
                        .filter(
                            ProductVariant.id == variant_id,
                            ProductVariant.tenant_id == tenant_id,
                        )
                        .first()
                    )
                    if not variant:
                        raise NotFoundException(f"ProductVariant {variant_id} not found")
                    if variant.product_id != product.id:
                        raise AppException(f"ProductVariant {variant_id} does not belong to product {product.id}")
                order.items.append(
                    self._calculate_item_totals(product, item_data, same_state=same_state)
                )
            order.subtotal = sum(
                (item.unit_price * item.quantity - item.discount for item in order.items),
                Decimal("0.00"),
            ).quantize(Decimal("0.01"))
            items_replaced = True
            del update_data["items"]

        if "customer_id" in update_data:

            customer_id = update_data["customer_id"]

            if customer_id is not None:
                self._get_customer(
                    tenant_id,
                    customer_id,
                )

        if "coupon_code" in update_data:

            coupon_code = update_data["coupon_code"]

            if coupon_code is None:

                discount_percentage = (
                    update_data.get(
                        "discount_amount",
                        Decimal("0.00"),
                    )
                )

                update_data["discount_amount"] = (
                    self._calculate_order_discount(
                        order.subtotal,
                        discount_percentage,
                    )
                )

            else:

                coupon = self._validate_coupon(
                    tenant_id=tenant_id,
                    coupon_code=coupon_code,
                    order_amount=order.subtotal,
                )

                update_data["coupon_code"] = coupon.code

                if order.status == OrderStatus.DRAFT.value:
                    update_data["discount_amount"] = Decimal("0.00")
                else:
                    update_data["discount_amount"] = (
                        self._calculate_coupon_discount(
                            coupon,
                            order.subtotal,
                        )
                    )

        elif "discount_amount" in update_data:

            if order.coupon_code:

                coupon = self._validate_coupon(
                    tenant_id=tenant_id,
                    coupon_code=order.coupon_code,
                    order_amount=order.subtotal,
                )

                if order.status == OrderStatus.DRAFT.value:
                    update_data["discount_amount"] = Decimal("0.00")
                else:
                    update_data["discount_amount"] = (
                        self._calculate_coupon_discount(
                            coupon,
                            order.subtotal,
                        )
                    )

            else:

                update_data["discount_amount"] = (
                    self._calculate_order_discount(
                        order.subtotal,
                        update_data["discount_amount"],
                    )
                )

        elif items_replaced and order.coupon_code:
            self._validate_coupon(
                tenant_id=tenant_id,
                coupon_code=order.coupon_code,
                order_amount=order.subtotal,
            )

        if "delivery_address" in update_data and "delivery_pincode" not in update_data:
            import re
            match = re.search(r"\b([1-9]\d{5})\b", update_data["delivery_address"] or "")
            if match:
                update_data["delivery_pincode"] = match.group(1)

        for key, value in update_data.items():
            setattr(
                order,
                key,
                value,
            )

        if "delivery_status" in update_data and update_data["delivery_status"] is not None:
            new_del_status = update_data["delivery_status"]
            order.delivery_status = new_del_status
            if order.delivery:
                order.delivery.status = new_del_status
            elif order.order_type == "ecommerce" or order.delivery_address:
                delivery = Delivery(
                    tenant_id=tenant_id,
                    order_id=order.id,
                    status=new_del_status,
                )
                self.db.add(delivery)
                order.delivery = delivery

            delivery_tracking = OrderTracking(
                order_id=order.id,
                status=new_del_status,
                remarks=f"Delivery status updated to '{new_del_status}'",
            )
            self.db.add(delivery_tracking)

        self._recalculate_order(order)

        return self.repo.update(order)

    def confirm_order(
        self,
        tenant_id: int,
        order_id: int,
        commit: bool = True,
        user: Optional[User] = None,
    ) -> Order:

        order = self.get_order(
            tenant_id,
            order_id,
            user=user,
        )

        if order.status != OrderStatus.DRAFT.value:
            raise AppException(
                "Only draft orders can be confirmed"
            )

        self._get_store(
            tenant_id,
            order.store_id,
        )

        if order.customer_id is not None:
            self._get_customer(
                tenant_id,
                order.customer_id,
            )

        from app.schemas.inventory import StockOutRequest

        try:
            with self.db.begin_nested():
                # 1. Lock Order row first, re-verify DRAFT state, and claim status transition atomically
                order = (
                    self.db.query(Order)
                    .filter(
                        Order.id == order_id,
                        Order.tenant_id == tenant_id,
                    )
                    .with_for_update()
                    .first()
                )
                if not order:
                    raise NotFoundException("Order not found")

                if order.status != OrderStatus.DRAFT.value:
                    raise AppException("Only draft orders can be confirmed")

                claimed = (
                    self.db.query(Order)
                    .filter(
                        Order.id == order_id,
                        Order.tenant_id == tenant_id,
                        Order.status == OrderStatus.DRAFT.value,
                    )
                    .update({Order.status: OrderStatus.CONFIRMED.value}, synchronize_session=False)
                )
                if claimed == 0:
                    raise ConflictException("Order confirmation conflict: order status was already modified")

                order.status = OrderStatus.CONFIRMED.value

                # 2. Pre-lock distinct Product rows -> canonical Inventory rows in deterministic order
                sorted_product_ids = sorted({int(it.product_id) for it in order.items})
                prod_map: dict[int, Product] = {}
                if sorted_product_ids:
                    locked_products = (
                        self.db.query(Product)
                        .filter(
                            Product.tenant_id == tenant_id,
                            Product.id.in_(sorted_product_ids),
                        )
                        .order_by(Product.id.asc())
                        .with_for_update()
                        .all()
                    )
                    prod_map = {p.id: p for p in locked_products}
                    (
                        self.db.query(Inventory)
                        .filter(
                            Inventory.tenant_id == tenant_id,
                            Inventory.store_id == order.store_id,
                            Inventory.product_id.in_(sorted_product_ids),
                            Inventory.batch_id.is_(None),
                        )
                        .order_by(Inventory.store_id.asc(), Inventory.product_id.asc(), Inventory.id.asc())
                        .with_for_update()
                        .all()
                    )

                for item in sorted(
                    order.items,
                    key=lambda it: (order.store_id, it.product_id, it.id or 0),
                ):
                    product = prod_map.get(item.product_id)
                    if not product:
                        raise NotFoundException(f"Product {item.product_id} not found")

                    variant_id = getattr(item, "variant_id", None)

                    if self._is_batch_managed(product, order.store_id, variant_id=variant_id):
                        if variant_id is None:
                            self.inventory_service.reconcile_unbatched_inventory_for_sale(
                                tenant_id=tenant_id,
                                store_id=order.store_id,
                                product_id=item.product_id,
                            )
                        # Batch allocation path:
                        alloc_svc = BatchAllocationService(self.db, user=user)
                        alloc_result = alloc_svc.allocate(
                            tenant_id=tenant_id,
                            store_id=order.store_id,
                            product_id=item.product_id,
                            requested_quantity=Decimal(str(item.quantity)),
                            variant_id=variant_id,
                            strategy="AUTO",
                            reference_id=order.id,
                            reference_type="ORDER",
                            notes=f"Order {order.order_number} confirmation",
                            commit=False,
                        )

                        # Persist OrderItemBatchAllocation rows
                        for alloc in alloc_result.allocations:
                            allocation_row = OrderItemBatchAllocation(
                                order_item_id=item.id,
                                batch_id=alloc.batch_id,
                                quantity=alloc.allocated_quantity,
                                unit_cost=alloc.unit_cost,
                            )
                            self.db.add(allocation_row)
                    else:
                        # Non-batch product path:
                        self.inventory_service.stock_out(
                            tenant_id,
                            StockOutRequest(
                                store_id=order.store_id,
                                product_id=item.product_id,
                                quantity=item.quantity,
                            ),
                            commit=False,
                            created_by=getattr(user, "id", None) if user else None,
                        )

                if order.coupon_code and order.discount_amount == Decimal("0.00"):
                    coupon = self._validate_coupon(
                        tenant_id=tenant_id,
                        coupon_code=order.coupon_code,
                        order_amount=order.subtotal,
                    )
                    coupon_discount = self._calculate_coupon_discount(
                        coupon,
                        order.subtotal,
                    )
                    order.discount_amount = coupon_discount
                    self._recalculate_order(order)
                    coupon.used_count += 1

                if order.order_type == "ecommerce" or order.delivery_address:
                    existing_delivery = (
                        self.db.query(Delivery)
                        .filter(
                            Delivery.tenant_id == tenant_id,
                            Delivery.order_id == order.id,
                        )
                        .first()
                    )
                    if not existing_delivery:
                        delivery = Delivery(
                            tenant_id=tenant_id,
                            order_id=order.id,
                            status="pending",
                        )
                        self.db.add(delivery)

                        delivery_tracking = OrderTracking(
                            order_id=order.id,
                            status="pending",
                            remarks="Delivery created with status 'pending'",
                        )
                        self.db.add(delivery_tracking)

                tracking = OrderTracking(
                    order_id=order.id,
                    status=OrderStatus.CONFIRMED.value,
                    remarks="Order confirmed",
                )
                self.db.add(tracking)

                if order.customer_id is not None:
                    customer = self._get_customer(
                        tenant_id,
                        order.customer_id,
                    )
                    customer.total_spend = int(
                        (customer.total_spend or 0)
                        + round(order.total_amount)
                    )

                self.db.flush()

            if commit:
                self.db.commit()
                self.db.refresh(order)
                try:
                    from app.services.notification_events import emit_order_event
                    emit_order_event(self.db, order=order, event_type="confirmed")
                except Exception:
                    pass
                if order.customer_id is not None:
                    try:
                        from app.services.sms_service import SMSService

                        sms_svc = SMSService(self.db)
                        if sms_svc.is_automation_enabled(
                            tenant_id,
                            "auto_send_order_confirm",
                            store_id=order.store_id,
                        ):
                            store_name = order.store.name if getattr(order, "store", None) else "Retail Store"
                            sms_svc.send_order_confirmation_sms(
                                tenant_id=tenant_id,
                                store_id=order.store_id,
                                customer_id=order.customer_id,
                                order_id=order.id,
                                order_number=order.order_number,
                                total_amount=order.total_amount,
                                phone=None,
                                store_name=store_name,
                            )
                    except Exception:
                        pass
            else:
                self.db.flush()
            return order
        except OperationalError as exc:
            if commit:
                self.db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            if commit:
                self.db.rollback()
            raise

    def cancel_order(
        self,
        tenant_id: int,
        order_id: int,
        restore_stock: bool = False,
        user: Optional[User] = None,
    ) -> Order:

        self.get_order(
            tenant_id,
            order_id,
            user=user,
        )

        cancellable_statuses = [
            OrderStatus.DRAFT.value,
            OrderStatus.PENDING.value,
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
        ]

        try:
            # 1. Lock Order row first, validate status, and prepare cancellation
            order = (
                self.db.query(Order)
                .filter(
                    Order.id == order_id,
                    Order.tenant_id == tenant_id,
                )
                .with_for_update()
                .first()
            )
            if not order:
                raise NotFoundException("Order not found")

            if order.status not in cancellable_statuses:
                raise AppException(
                    "Order cannot be cancelled in current status"
                )

            previous_status = order.status
            if (
                previous_status == OrderStatus.PENDING.value
                and (order.order_type or "").strip().lower() == "online"
                and order.customer_id is not None
            ):
                # Route online PENDING orders through StorefrontService.cancel_order() so inventory,
                # batch allocations, wallet refund, and delivery cancellation stay atomic & consistent.
                from app.schemas.storefront import StorefrontOrderCancelRequest
                from app.services.storefront_service import StorefrontService

                StorefrontService(self.db).cancel_order(
                    tenant_id=tenant_id,
                    customer_id=order.customer_id,
                    order_id=order.id,
                    payload=StorefrontOrderCancelRequest(reason="Cancelled by store staff"),
                    user=user,
                    user_id=getattr(user, "id", None) if user else None,
                )
                self.db.expire_all()
                return self.get_order(tenant_id, order_id, user=user)

            from app.models.invoice import Invoice
            from app.models.payment import Payment
            active_inv = (
                self.db.query(Invoice)
                .filter(
                    Invoice.tenant_id == tenant_id,
                    Invoice.order_id == order.id,
                    Invoice.status.notin_(["cancelled", "void"]),
                )
                .first()
            )
            if active_inv is not None and (order.payment_status or "").strip().lower() == "paid":
                raise ConflictException(
                    f"Order #{order.order_number} has paid invoice #{active_inv.invoice_number}; process cancellation via Billing refunds"
                )

            claimed = (
                self.db.query(Order)
                .filter(
                    Order.id == order_id,
                    Order.tenant_id == tenant_id,
                    Order.status.in_(cancellable_statuses),
                )
                .update({Order.status: OrderStatus.CANCELLED.value}, synchronize_session=False)
            )
            if claimed == 0:
                self.db.rollback()
                raise ConflictException("Order cancellation conflict: order status was already modified")

            order.status = OrderStatus.CANCELLED.value

            if restore_stock and previous_status in (
                OrderStatus.CONFIRMED.value,
                OrderStatus.PROCESSING.value,
            ):
                from app.schemas.inventory import StockInRequest

                actor_id = getattr(user, "id", None) if user else None
                alloc_svc = BatchAllocationService(self.db, user=user)

                # 2. Pre-lock Product -> canonical Inventory BEFORE locking OrderItemBatchAllocation rows
                sorted_product_ids = sorted({int(it.product_id) for it in order.items})
                prod_map: dict[int, Product] = {}
                if sorted_product_ids:
                    locked_products = (
                        self.db.query(Product)
                        .filter(
                            Product.tenant_id == tenant_id,
                            Product.id.in_(sorted_product_ids),
                        )
                        .order_by(Product.id.asc())
                        .with_for_update()
                        .all()
                    )
                    prod_map = {p.id: p for p in locked_products}
                    if order.store_id is not None:
                        (
                            self.db.query(Inventory)
                            .filter(
                                Inventory.tenant_id == tenant_id,
                                Inventory.store_id == order.store_id,
                                Inventory.product_id.in_(sorted_product_ids),
                                Inventory.batch_id.is_(None),
                            )
                            .order_by(Inventory.store_id.asc(), Inventory.product_id.asc(), Inventory.id.asc())
                            .with_for_update()
                            .all()
                        )

                for item in sorted(
                    order.items,
                    key=lambda it: (order.store_id, it.product_id, it.id or 0),
                ):
                    product = prod_map.get(item.product_id)
                    if not product:
                        continue

                    allocations = (
                        self.db.query(OrderItemBatchAllocation)
                        .filter(OrderItemBatchAllocation.order_item_id == item.id)
                        .order_by(OrderItemBatchAllocation.id.asc())
                        .with_for_update()
                        .all()
                    )
                    if allocations:
                        unreturned = sum(
                            (
                                max(Decimal("0"), a.quantity - (getattr(a, "returned_quantity", None) or Decimal("0")))
                                for a in allocations
                            ),
                            Decimal("0"),
                        )
                        if unreturned > Decimal("0"):
                            alloc_svc.restore_batch_allocation(
                                tenant_id=tenant_id,
                                store_id=order.store_id,
                                order_item_id=item.id,
                                quantity_to_restore=unreturned,
                                condition="sellable",
                                reference_id=order.id,
                                reference_type="ORDER_CANCEL",
                                notes=f"Order {order.order_number} cancelled (batch stock restored)",
                                commit=False,
                            )
                    else:
                        is_batch_tracked = bool(getattr(product, "track_batch", False))
                        if is_batch_tracked:
                            raise ConflictException(
                                f"Cannot safely cancel order #{order.order_number}: batch-tracked product "
                                f"#{item.product_id} has no batch allocation records."
                            )
                        self.inventory_service.stock_in(
                            tenant_id,
                            StockInRequest(
                                store_id=order.store_id,
                                product_id=item.product_id,
                                quantity=item.quantity,
                                notes=f"Order {order.order_number} cancelled (stock restored)",
                            ),
                            commit=False,
                            movement_type=StockMovementType.RETURN.value,
                            reference_id=order.id,
                            reference_type="ORDER_CANCEL",
                            created_by=actor_id,
                        )

            tracking = OrderTracking(
                order_id=order.id,
                status=OrderStatus.CANCELLED.value,
                remarks="Order cancelled" + (" (stock restored)" if restore_stock else ""),
            )

            self.db.add(tracking)

            if (
                active_inv is None
                and order.customer_id is not None
                and str(getattr(order, "payment_method", "") or "").strip().lower() == "wallet"
                and str(getattr(order, "payment_status", "") or "").strip().lower() == "paid"
                and Decimal(str(order.total_amount or 0)) > Decimal("0.00")
            ):
                from app.services.customer_service import CustomerService
                CustomerService(self.db).apply_wallet_credit(
                    tenant_id=tenant_id,
                    customer_id=order.customer_id,
                    amount=Decimal(str(order.total_amount)).quantize(Decimal("0.01")),
                    reference_no=f"REFUND-{order.order_number}",
                    remarks=f"Refund for cancelled order #{order.order_number}",
                    order_id=order.id,
                    commit=False,
                )
                order.payment_status = "refunded"

            updated_order = self.repo.update(order)
            try:
                from app.services.notification_events import emit_order_event
                emit_order_event(
                    self.db,
                    order=updated_order,
                    event_type="cancelled",
                    actor_user_id=actor_id,
                )
            except Exception:
                pass
            return updated_order
        except OperationalError as exc:
            self.db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            self.db.rollback()
            raise

    def update_order_status(
        self,
        tenant_id: int,
        order_id: int,
        status: str,
        remarks: str | None = None,
        user: Optional[User] = None,
        commit: bool = True,
    ):

        self.get_order(
            tenant_id,
            order_id,
            user=user,
        )

        allowed_transitions = {
            OrderStatus.DRAFT.value: set(),
            OrderStatus.PENDING.value: {
                OrderStatus.CONFIRMED.value,
                OrderStatus.PROCESSING.value,
            },
            OrderStatus.CONFIRMED.value: {
                OrderStatus.PROCESSING.value,
                OrderStatus.SHIPPED.value,
            },
            OrderStatus.PROCESSING.value: {
                OrderStatus.SHIPPED.value,
            },
            OrderStatus.SHIPPED.value: {
                OrderStatus.DELIVERED.value,
                OrderStatus.PARTIALLY_RETURNED.value,
                OrderStatus.RETURNED.value,
            },
            OrderStatus.DELIVERED.value: {
                OrderStatus.PARTIALLY_RETURNED.value,
                OrderStatus.RETURNED.value,
                OrderStatus.REFUNDED.value,
            },
            OrderStatus.PARTIALLY_RETURNED.value: {
                OrderStatus.RETURNED.value,
                OrderStatus.REFUNDED.value,
            },
            OrderStatus.RETURNED.value: {
                OrderStatus.REFUNDED.value,
            },
            OrderStatus.CANCELLED.value: set(),
            OrderStatus.REFUNDED.value: set(),
        }

        cancellable_via_cancel_endpoint = {
            OrderStatus.DRAFT.value,
            OrderStatus.PENDING.value,
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
        }

        try:
            with self.db.begin_nested():
                # 1. Lock Order row first (Order -> Customer lock discipline)
                order = (
                    self.db.query(Order)
                    .filter(
                        Order.id == order_id,
                        Order.tenant_id == tenant_id,
                    )
                    .with_for_update()
                    .first()
                )
                if not order:
                    raise NotFoundException("Order not found")

                current_status = order.status

                if current_status == OrderStatus.DRAFT.value and status == OrderStatus.CONFIRMED.value:
                    raise AppException(
                        "Draft orders cannot be confirmed via /status; use POST /api/v1/orders/{order_id}/confirm",
                        status_code=422,
                    )

                if status == OrderStatus.CANCELLED.value and current_status in cancellable_via_cancel_endpoint:
                    raise AppException(
                        f"Orders in '{current_status}' status cannot be cancelled via /status; use POST /api/v1/orders/{{order_id}}/cancel",
                        status_code=422,
                    )

                if status == current_status:
                    raise AppException(
                        f"Order is already {current_status}"
                    )

                if status not in allowed_transitions.get(
                    current_status,
                    set(),
                ):
                    raise AppException(
                        f"Cannot change order status "
                        f"from '{current_status}' to '{status}'"
                    )

                # 2. Tenant-scoped atomic conditional transition
                claimed = (
                    self.db.query(Order)
                    .filter(
                        Order.id == order_id,
                        Order.tenant_id == tenant_id,
                        Order.status == current_status,
                    )
                    .update({Order.status: status}, synchronize_session=False)
                )
                if claimed == 0:
                    raise ConflictException(
                        "Order status update conflict: order status was already modified"
                    )

                order.status = status

                if status == OrderStatus.DELIVERED.value and order.customer_id is not None:
                    customer = (
                        self.db.query(Customer)
                        .filter(
                            Customer.id == order.customer_id,
                            Customer.tenant_id == tenant_id,
                        )
                        .with_for_update()
                        .first()
                    )
                    if customer:
                        pts = int(order.total_amount // Decimal("100"))
                        if pts > 0:
                            customer.loyalty_points = (customer.loyalty_points or 0) + pts
                            loyalty_entry = LoyaltyPoint(
                                customer_id=customer.id,
                                points_earned=pts,
                                points_redeemed=0,
                                balance_points=customer.loyalty_points,
                            )
                            self.db.add(loyalty_entry)

                tracking = OrderTracking(
                    order_id=order.id,
                    status=status,
                    remarks=remarks,
                )
                self.db.add(tracking)
                self.db.flush()

            if commit:
                self.db.commit()
                self.db.refresh(order)
                try:
                    from app.services.notification_events import emit_order_event
                    emit_order_event(
                        self.db,
                        order=order,
                        event_type=status,
                        actor_user_id=getattr(user, "id", None) if user else None,
                    )
                except Exception:
                    pass
                if status in {OrderStatus.SHIPPED.value, OrderStatus.DELIVERED.value}:
                    try:
                        from app.services.sms_service import SMSService

                        SMSService(self.db).send_delivery_status_sms(
                            tenant_id=tenant_id,
                            store_id=order.store_id,
                            customer_id=order.customer_id,
                            order_id=order.id,
                            order_number=order.order_number,
                            delivery_status=status,
                        )
                    except Exception:
                        pass
            else:
                self.db.flush()
            return order
        except OperationalError as exc:
            if commit:
                self.db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            if commit:
                self.db.rollback()
            raise

    def get_order_tracking(
        self,
        tenant_id: int,
        order_id: int,
        user: Optional[User] = None,
    ):

        order = self.get_order(
            tenant_id,
            order_id,
            user=user,
        )

        return (
            self.db.query(OrderTracking)
            .filter(
                OrderTracking.order_id == order.id
            )
            .order_by(
                OrderTracking.created_at.desc(),
                OrderTracking.id.desc(),
            )
            .all()
        )

    def get_customer_history(
        self,
        tenant_id: int,
        customer_id: int,
        store_id: Optional[int] = None,
        user: Optional[User] = None,
    ):

        self._get_customer(
            tenant_id,
            customer_id,
        )

        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view customer history for another store",
            )
            if user is not None
            else store_id
        )

        orders_query = self.db.query(Order).filter(
            Order.tenant_id == tenant_id,
            Order.customer_id == customer_id,
        )
        if effective_store_id is not None:
            orders_query = orders_query.filter(Order.store_id == effective_store_id)
        orders = (
            orders_query
            .order_by(
                Order.created_at.desc()
            )
            .all()
        )
        if not orders:
            return {
                "success": True,
                "message": "No orders found for this customer",
                "customer_id": customer_id,
                "orders": [],
                "data": [],
            }
        return {
            "success": True,
            "message": "Orders retrieved successfully",
            "customer_id": customer_id,
            "orders": [OrderResponse.model_validate(o) for o in orders],
            "data": [OrderResponse.model_validate(o) for o in orders],
        }


    def add_order_items(
        self,
        tenant_id: int,
        order_id: int,
        items: list[OrderItemCreate],
        user: Optional[User] = None,
    ) -> Order:
        order = self.get_order(tenant_id, order_id, user=user)
        if order.status != OrderStatus.DRAFT.value:
            raise AppException("Line items can only be added to draft orders")

        existing_keys = {
            (item.product_id, getattr(item, "variant_id", None))
            for item in order.items
        }

        for item_data in items:
            key = (item_data.product_id, getattr(item_data, "variant_id", None))
            if key in existing_keys:
                raise AppException(f"Product {item_data.product_id} already exists in order")
            existing_keys.add(key)

            product = (
                self.db.query(Product)
                .filter(
                    Product.id == item_data.product_id,
                    Product.tenant_id == tenant_id,
                )
                .first()
            )
            if not product:
                raise NotFoundException(f"Product {item_data.product_id} not found")

            variant_id = getattr(item_data, "variant_id", None)
            if variant_id is not None:
                variant = (
                    self.db.query(ProductVariant)
                    .filter(
                        ProductVariant.id == variant_id,
                        ProductVariant.tenant_id == tenant_id,
                    )
                    .first()
                )
                if not variant or variant.product_id != product.id:
                    raise AppException(f"ProductVariant {variant_id} does not belong to product {product.id}")

            order.items.append(
                self._calculate_item_totals(product, item_data, same_state=True)
            )

        self._recalculate_order(order)
        tracking = OrderTracking(
            order_id=order.id,
            status=OrderStatus.DRAFT.value,
            remarks=f"Added {len(items)} line item(s)",
        )
        self.db.add(tracking)
        return self.repo.update(order)

    def pos_checkout(
        self,
        tenant_id: int,
        user_id: int,
        data: POSCheckoutRequest,
    ) -> dict:
        user = (
            self.db.query(User)
            .filter(
                User.id == user_id,
                User.tenant_id == tenant_id,
            )
            .first()
        )
        if not user:
            raise ForbiddenException("Access denied: user context required")

        data.store_id = resolve_authorized_store_id(
            self.db,
            user,
            data.store_id,
            allow_tenant_default=False,
            missing_store_msg="Access denied: user has no assigned store",
            cross_store_msg="Access denied: cannot create order for another store",
            not_found_msg="Store not found",
        )

        store = self._get_store(tenant_id, data.store_id)
        if data.customer_id is not None:
            self._get_customer(tenant_id, data.customer_id)

        try:
            with self.db.begin_nested():
                order = Order(
                    tenant_id=tenant_id,
                    store_id=data.store_id,
                    customer_id=data.customer_id,
                    user_id=user_id,
                    order_number=self._generate_order_number(
                        tenant_id=tenant_id, store_id=data.store_id
                    ),
                    order_type="pos",
                    status=OrderStatus.CONFIRMED.value,
                    coupon_code=data.coupon_code,
                    payment_method=data.payment.payment_method,
                    payment_status="paid",
                    discount_amount=Decimal("0.00"),
                    notes=data.notes,
                )

                same_state = data.same_state
                for item_data in data.items:
                    product = (
                        self.db.query(Product)
                        .filter(
                            Product.id == item_data.product_id,
                            Product.tenant_id == tenant_id,
                        )
                        .first()
                    )
                    if not product:
                        raise NotFoundException(f"Product {item_data.product_id} not found")

                    if hasattr(product, "is_active") and not product.is_active:
                        raise AppException(f"Product {product.id} is inactive")

                    if (
                        getattr(product, "track_expiry", False)
                        and not getattr(product, "track_batch", False)
                        and getattr(product, "expiry_date", None)
                        and product.expiry_date < date.today()
                    ):
                        raise AppException(f"Product {product.id} has expired")

                    variant_id = getattr(item_data, "variant_id", None)
                    variant = None
                    if variant_id is not None:
                        variant = (
                            self.db.query(ProductVariant)
                            .filter(
                                ProductVariant.id == variant_id,
                                ProductVariant.tenant_id == tenant_id,
                            )
                            .first()
                        )
                        if not variant or variant.product_id != product.id:
                            raise AppException(f"ProductVariant {variant_id} does not belong to product {product.id}")
                        if hasattr(variant, "is_active") and not variant.is_active:
                            raise AppException(f"ProductVariant {variant_id} is inactive")

                    order.items.append(
                        self._calculate_item_totals(product, item_data, same_state=same_state, variant=variant)
                    )

                subtotal = sum(
                    (item.unit_price * item.quantity - item.discount for item in order.items),
                    Decimal("0.00")
                ).quantize(Decimal("0.01"))

                coupon = None
                if data.coupon_code:
                    coupon = self._validate_coupon(
                        tenant_id=tenant_id,
                        coupon_code=data.coupon_code,
                        order_amount=subtotal,
                    )
                    coupon_discount = self._calculate_coupon_discount(coupon, subtotal)
                    order.coupon_code = coupon.code
                    order.discount_amount = coupon_discount
                else:
                    order.discount_amount = self._calculate_order_discount(subtotal, data.discount_amount)

                self._recalculate_order(order)
                self.db.add(order)
                self.db.flush()

                # Deduct inventory immediately in deterministic (store_id, product_id, order_item_id) order
                from app.schemas.inventory import StockOutRequest
                for item in sorted(
                    order.items,
                    key=lambda it: (order.store_id, it.product_id, it.id or 0),
                ):
                    product = (
                        self.db.query(Product)
                        .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                        .first()
                    )
                    variant_id = getattr(item, "variant_id", None)
                    if self._is_batch_managed(product, order.store_id, variant_id=variant_id):
                        alloc_result = BatchAllocationService(self.db, user=user).allocate(
                            tenant_id=tenant_id,
                            store_id=order.store_id,
                            product_id=item.product_id,
                            requested_quantity=Decimal(str(item.quantity)),
                            variant_id=variant_id,
                            strategy="AUTO",
                            reference_id=order.id,
                            reference_type="ORDER",
                            notes=f"POS Order {order.order_number}",
                            commit=False,
                        )
                        for alloc in alloc_result.allocations:
                            allocation_row = OrderItemBatchAllocation(
                                order_item_id=item.id,
                                batch_id=alloc.batch_id,
                                quantity=alloc.allocated_quantity,
                                unit_cost=alloc.unit_cost,
                            )
                            self.db.add(allocation_row)
                    else:
                        self.inventory_service.stock_out(
                            tenant_id,
                            StockOutRequest(
                                store_id=order.store_id,
                                product_id=item.product_id,
                                quantity=item.quantity,
                            ),
                            commit=False,
                            created_by=user_id,
                        )

                # Coupon redemption increment
                if coupon:
                    coupon.used_count += 1
                    try:
                        from app.models.coupon import CouponRedemption
                        redemption = CouponRedemption(
                            tenant_id=tenant_id,
                            coupon_id=coupon.id,
                            order_id=order.id,
                            customer_id=order.customer_id,
                            discount_amount=order.discount_amount,
                            order_amount=order.total_amount,
                        )
                        self.db.add(redemption)
                    except Exception:
                        pass

                # Customer spend increment
                customer = None
                if order.customer_id is not None:
                    customer = self._get_customer(tenant_id, order.customer_id)
                    customer.total_spend = int((customer.total_spend or 0) + round(order.total_amount))

                # Payments
                tendered_amount = data.payment.amount if data.payment.amount is not None else order.total_amount
                if tendered_amount < order.total_amount:
                    raise AppException(f"Tendered amount ({tendered_amount}) is less than total amount ({order.total_amount})")
                change_due = (tendered_amount - order.total_amount).quantize(Decimal("0.01"))

                effective_shift_id = None
                try:
                    from app.models.pos_shift import POSShift
                    active_shift = (
                        self.db.query(POSShift)
                        .filter(
                            POSShift.tenant_id == tenant_id,
                            POSShift.cashier_id == user_id,
                            POSShift.store_id == data.store_id,
                            POSShift.status == "open",
                        )
                        .first()
                    )
                    if active_shift:
                        effective_shift_id = active_shift.id
                except Exception:
                    effective_shift_id = None

                from app.models.payment import Payment
                payment = Payment(
                    tenant_id=tenant_id,
                    order_id=order.id,
                    shift_id=effective_shift_id,
                    customer_id=order.customer_id,
                    payment_method=data.payment.payment_method,
                    status="completed",
                    amount=order.total_amount,
                    amount_tendered=tendered_amount,
                    change_due=change_due,
                    transaction_id=data.payment.transaction_id or f"TXN-{uuid.uuid4().hex[:10].upper()}",
                    paid_at=datetime.utcnow(),
                )
                self.db.add(payment)
                self.db.flush()

                # Invoice generation
                invoice = None
                if data.generate_invoice:
                    from app.models.invoice_item import InvoiceItem
                    from app.services.document_number_service import DocumentNumberService

                    invoice_number = DocumentNumberService(self.db).generate_invoice_number(
                        tenant_id=tenant_id,
                        store_id=order.store_id,
                    )
                    invoice = Invoice(
                        tenant_id=tenant_id,
                        store_id=order.store_id,
                        order_id=order.id,
                        invoice_number=invoice_number,
                        status="paid",
                        subtotal=order.subtotal,
                        discount_amount=order.discount_amount,
                        tax_amount=order.tax_amount,
                        cgst_amount=order.cgst_amount,
                        sgst_amount=order.sgst_amount,
                        igst_amount=order.igst_amount,
                        total_amount=order.total_amount,
                        is_b2b=bool(customer and getattr(customer, "gstin", None)),
                    )
                    self.db.add(invoice)
                    self.db.flush()
                    invoice.pdf_url = f"/api/v1/invoices/{invoice.id}/pdf"

                    for item in order.items:
                        item_prod = (
                            self.db.query(Product)
                            .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                            .first()
                        )
                        item_var = None
                        if getattr(item, "variant_id", None) is not None:
                            item_var = (
                                self.db.query(ProductVariant)
                                .filter(ProductVariant.id == item.variant_id, ProductVariant.tenant_id == tenant_id)
                                .first()
                            )
                        resolved_gst_rate = getattr(item, "_tax_rate", None)
                        if resolved_gst_rate is None and item_prod:
                            from app.utils.gst_engine import resolve_gst_rate
                            resolved_gst_rate = resolve_gst_rate(self.db, tenant_id, item_prod)
                        if resolved_gst_rate is None:
                            resolved_gst_rate = Decimal("0.00")

                        inv_item = InvoiceItem(
                            invoice_id=invoice.id,
                            product_id=item.product_id,
                            variant_id=getattr(item, "variant_id", None),
                            product_name=item_prod.name if item_prod else (getattr(item, "product_name", "") or "Item"),
                            sku=(item_var.sku if item_var else (item_prod.sku if item_prod else "")) or "",
                            hsn_code=item_prod.hsn_code if item_prod else None,
                            unit=(item_prod.unit if item_prod else None) or "pcs",
                            quantity=Decimal(str(item.quantity)),
                            unit_price=item.unit_price,
                            discount_amount=item.discount_amount,
                            gst_rate=resolved_gst_rate,
                            gst_amount=item.tax_amount,
                            cgst_amount=getattr(item, "cgst_amount", Decimal("0.00")) or Decimal("0.00"),
                            sgst_amount=getattr(item, "sgst_amount", Decimal("0.00")) or Decimal("0.00"),
                            igst_amount=getattr(item, "igst_amount", Decimal("0.00")) or Decimal("0.00"),
                            total_amount=item.total_amount,
                        )
                        self.db.add(inv_item)

                    payment.invoice_id = invoice.id

                # Tracking
                tracking = OrderTracking(
                    order_id=order.id,
                    status=OrderStatus.CONFIRMED.value,
                    remarks="Instant POS checkout and payment settlement completed",
                )
                self.db.add(tracking)

            self.db.commit()
            self.db.refresh(order)
            if invoice:
                self.db.refresh(invoice)
            if payment:
                self.db.refresh(payment)

            try:
                from app.services.notification_events import emit_order_event
                emit_order_event(
                    self.db,
                    order=order,
                    event_type="pos_completed",
                    actor_user_id=user_id,
                )
            except Exception:
                pass

            return {
                "order": order,
                "payment": payment,
                "invoice": invoice,
                "change_due": change_due,
            }
        except Exception:
            self.db.rollback()
            raise

    _REVENUE_ORDER_STATUSES = {
        OrderStatus.CONFIRMED.value,
        OrderStatus.PROCESSING.value,
        OrderStatus.SHIPPED.value,
        OrderStatus.DELIVERED.value,
        OrderStatus.PARTIALLY_RETURNED.value,
        "completed",
    }

    def get_order_stats(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
    ) -> dict:
        if store_id is not None:
            if isinstance(store_id, bool) or not isinstance(store_id, int) or store_id <= 0:
                raise AppException("Store ID must be a positive integer", status_code=422)
            store = (
                self.db.query(Store.id)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id)
                .first()
            )
            if not store:
                raise NotFoundException(f"Store with ID {store_id} not found")

        self._validate_date_range(date_from, date_to)

        status_expr = func.lower(func.trim(func.coalesce(Order.status, "")))
        query = (
            self.db.query(
                status_expr.label("status_key"),
                func.count(Order.id).label("order_count"),
                func.coalesce(func.sum(Order.total_amount), Decimal("0.00")).label("revenue_sum"),
            )
            .filter(Order.tenant_id == tenant_id)
        )
        if store_id is not None:
            query = query.filter(Order.store_id == store_id)
        if date_from is not None:
            query = query.filter(Order.created_at >= date_from)
        if date_to is not None:
            query = query.filter(Order.created_at <= date_to)

        grouped_rows = query.group_by(status_expr).all()

        counts_by_status: dict[str, int] = {}
        revenue_order_count = 0
        total_revenue = Decimal("0.00")

        for status_key, count_val, rev_val in grouped_rows:
            norm_key = (status_key or "").strip().lower()
            count_int = int(count_val or 0)
            counts_by_status[norm_key] = counts_by_status.get(norm_key, 0) + count_int
            if norm_key in self._REVENUE_ORDER_STATUSES:
                revenue_order_count += count_int
                total_revenue += Decimal(str(rev_val or 0))

        total_revenue = total_revenue.quantize(Decimal("0.01"))
        avg_order_value = (
            (total_revenue / Decimal(revenue_order_count)).quantize(Decimal("0.01"))
            if revenue_order_count > 0
            else Decimal("0.00")
        )

        draft_orders = counts_by_status.get(OrderStatus.DRAFT.value, 0)
        pending_orders = counts_by_status.get(OrderStatus.PENDING.value, 0)
        confirmed_orders = counts_by_status.get(OrderStatus.CONFIRMED.value, 0)
        processing_orders = counts_by_status.get(OrderStatus.PROCESSING.value, 0)
        shipped_orders = counts_by_status.get(OrderStatus.SHIPPED.value, 0)
        completed_orders = (
            counts_by_status.get(OrderStatus.DELIVERED.value, 0)
            + counts_by_status.get("completed", 0)
        )
        cancelled_orders = counts_by_status.get(OrderStatus.CANCELLED.value, 0)
        partially_returned_orders = counts_by_status.get(OrderStatus.PARTIALLY_RETURNED.value, 0)
        returned_orders = counts_by_status.get(OrderStatus.RETURNED.value, 0)
        refunded_orders = counts_by_status.get(OrderStatus.REFUNDED.value, 0)

        # Deduct completed refunds for partially_returned orders so total_revenue reflects net retained sales
        if partially_returned_orders > 0:
            refund_query = (
                self.db.query(func.coalesce(func.sum(OrderReturn.refund_amount), Decimal("0.00")))
                .join(Order, Order.id == OrderReturn.order_id)
                .filter(
                    OrderReturn.tenant_id == tenant_id,
                    Order.tenant_id == tenant_id,
                    OrderReturn.status == "completed",
                    status_expr == OrderStatus.PARTIALLY_RETURNED.value,
                )
            )
            if store_id is not None:
                refund_query = refund_query.filter(Order.store_id == store_id)
            if date_from is not None:
                refund_query = refund_query.filter(Order.created_at >= date_from)
            if date_to is not None:
                refund_query = refund_query.filter(Order.created_at <= date_to)
            partial_refund_sum = Decimal(str(refund_query.scalar() or 0))
            total_revenue = max(Decimal("0.00"), total_revenue - partial_refund_sum).quantize(Decimal("0.01"))
            avg_order_value = (
                (total_revenue / Decimal(revenue_order_count)).quantize(Decimal("0.01"))
                if revenue_order_count > 0
                else Decimal("0.00")
            )

        known_statuses = {
            OrderStatus.DRAFT.value,
            OrderStatus.PENDING.value,
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
            OrderStatus.SHIPPED.value,
            OrderStatus.DELIVERED.value,
            "completed",
            OrderStatus.CANCELLED.value,
            OrderStatus.PARTIALLY_RETURNED.value,
            OrderStatus.RETURNED.value,
            OrderStatus.REFUNDED.value,
        }
        other_orders = sum(
            cnt for key, cnt in counts_by_status.items() if key not in known_statuses
        )
        total_orders = (
            draft_orders
            + pending_orders
            + confirmed_orders
            + processing_orders
            + shipped_orders
            + completed_orders
            + cancelled_orders
            + partially_returned_orders
            + returned_orders
            + refunded_orders
            + other_orders
        )

        return {
            "total_orders": total_orders,
            "total_revenue": total_revenue,
            "draft_orders": draft_orders,
            "pending_orders": pending_orders,
            "confirmed_orders": confirmed_orders,
            "processing_orders": processing_orders,
            "shipped_orders": shipped_orders,
            "completed_orders": completed_orders,
            "cancelled_orders": cancelled_orders,
            "partially_returned_orders": partially_returned_orders,
            "returned_orders": returned_orders,
            "refunded_orders": refunded_orders,
            "other_orders": other_orders,
            "average_order_value": avg_order_value,
        }

    def get_order_receipt(
        self,
        tenant_id: int,
        order_id: int,
        user: Optional[User] = None,
        base_url: Optional[str] = None,
    ) -> dict:
        order = self.get_order(tenant_id, order_id, user=user)
        store = self.db.query(Store).filter(Store.id == order.store_id, Store.tenant_id == tenant_id).first()
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=order.store_id,
        )
        store_name = branding.business_name or (store.name if store else "Retail Store")
        branch_name = branding.branch_name or (store.name if store else "")
        store_code = store.code if store else None
        store_address = branding.address or (
            f"{store.city or ''}, {store.state or ''} {store.pincode or ''}".strip(", ") if store else None
        )
        store_phone = branding.phone or (store.phone if store else None)
        gstin = branding.gstin if branding.show_gstin else None
        footer_text = branding.footer_text or f"Thank you for shopping with {store_name}."

        customer_name = None
        customer_phone = None
        if order.customer:
            customer_name = order.customer.name
            customer_phone = order.customer.phone

        items_receipt = []
        mrp_savings_total = Decimal("0.00")
        for it in order.items:
            p_name = it.product_name or (it.product.name if it.product else f"Product #{it.product_id}")
            u_price = Decimal(str(it.unit_price or 0))
            qty_d = Decimal(str(it.quantity or 1))
            mrp_val = (
                Decimal(str(it.product.mrp))
                if (it.product and getattr(it.product, "mrp", None) is not None)
                else u_price
            )
            if mrp_val < u_price:
                mrp_val = u_price
            mrp_savings_total += max(Decimal("0.00"), (mrp_val - u_price) * qty_d)
            disc_d = Decimal(str(it.discount_amount or 0))
            tax_amt_d = Decimal(str(it.tax_amount or 0))
            item_gst_rate = getattr(it, "tax_rate", None)
            if item_gst_rate is None and it.product is not None:
                item_gst_rate = getattr(it.product, "tax_rate", None)
            items_receipt.append({
                "name": p_name,
                "quantity": it.quantity,
                "gst_rate": item_gst_rate if item_gst_rate is not None else Decimal("0.00"),
                "gst_amount": tax_amt_d,
                "mrp": mrp_val,
                "unit_price": u_price,
                "tax_amount": it.tax_amount,
                "discount_amount": it.discount_amount,
                "line_amount": max(Decimal("0.00"), (qty_d * u_price - disc_d)).quantize(Decimal("0.01")),
                "total_amount": it.total_amount,
            })

        from app.models.payment import Payment
        payments = self.db.query(Payment).filter(Payment.order_id == order.id).all()
        completed_pmts = [
            p for p in payments
            if str(getattr(p, "status", "") or "").lower() in ("completed", "paid", "captured", "success")
        ]
        paid_sum = sum(Decimal(str(p.amount or 0)) for p in completed_pmts)
        tendered_vals = [Decimal(str(p.amount_tendered)) for p in payments if getattr(p, "amount_tendered", None) is not None]
        change_vals = [Decimal(str(p.change_due)) for p in payments if getattr(p, "change_due", None) is not None]
        txn_ids = [str(p.transaction_id) for p in payments if getattr(p, "transaction_id", None)]

        cashier = self.db.query(User).filter(User.id == order.user_id).first() if order.user_id else user
        cashier_name = (
            cashier.full_name.strip()
            if cashier and getattr(cashier, "full_name", None) and cashier.full_name.strip()
            else (cashier.email if cashier and getattr(cashier, "email", None) else None)
        )
        total_mrp_savings = (mrp_savings_total + Decimal(str(order.discount_amount or 0))).quantize(Decimal("0.01"))

        lines = []
        lines.append("=" * 40)
        lines.append(store_name.center(40))
        if store_code:
            lines.append(f"Store Code: {store_code}".center(40))
        if store_address:
            lines.append(store_address[:40].center(40))
        if store_phone:
            lines.append(f"Tel: {store_phone}".center(40))
        if gstin:
            lines.append(f"GSTIN: {gstin}".center(40))
        lines.append("-" * 40)
        lines.append(f"Order #: {order.order_number}")
        created_str = order.created_at.strftime("%Y-%m-%d %H:%M:%S") if order.created_at else ""
        lines.append(f"Date:    {created_str}")
        if customer_name:
            lines.append(f"Cust:    {customer_name} ({customer_phone or 'N/A'})")
        lines.append("-" * 40)
        lines.append(f"{'Item':<18} {'Qty':>3} {'Price':>8} {'Total':>8}")
        lines.append("-" * 40)
        for it in items_receipt:
            name_cut = it["name"][:18]
            lines.append(f"{name_cut:<18} {it['quantity']:>3} {it['unit_price']:>8.2f} {it['total_amount']:>8.2f}")
        lines.append("-" * 40)
        lines.append(f"{'Subtotal:':<24} {order.subtotal:>15.2f}")
        if order.discount_amount > 0:
            lines.append(f"{'Discount:':<24} -{order.discount_amount:>14.2f}")
        if order.cgst_amount > 0:
            lines.append(f"{'CGST:':<24} {order.cgst_amount:>15.2f}")
        if order.sgst_amount > 0:
            lines.append(f"{'SGST:':<24} {order.sgst_amount:>15.2f}")
        if order.igst_amount > 0:
            lines.append(f"{'IGST:':<24} {order.igst_amount:>15.2f}")
        if order.round_off != 0:
            lines.append(f"{'Round Off:':<24} {order.round_off:>15.2f}")
        lines.append("-" * 40)
        lines.append(f"{'TOTAL AMOUNT:':<20} INR {order.total_amount:>15.2f}")
        lines.append(f"Payment Status: {order.payment_status.upper()}")
        if order.payment_method:
            lines.append(f"Payment Method: {order.payment_method.upper()}")
        lines.append("=" * 40)
        lines.append(footer_text[:40].center(40))
        lines.append("=" * 40)
        lines.append("\n\n\n\x1b\x69")  # ESC/POS cut paper command

        formatted_receipt = "\n".join(lines)

        qr_data = None
        if branding.show_qr:
            from urllib.parse import urlencode
            from app.models.invoice import Invoice
            from app.utils.public_links import create_public_invoice_token

            pay_st = str(order.payment_status or "").lower().strip()
            total_dec = Decimal(str(order.total_amount or 0))
            if branding.upi_id and total_dec > Decimal("0.00") and pay_st in ("unpaid", "partial", "pending", ""):
                payee = str(branding.upi_payee_name or store_name).strip()
                qr_data = "upi://pay?" + urlencode(
                    {
                        "pa": branding.upi_id,
                        "pn": payee[:50],
                        "am": f"{total_dec:.2f}",
                        "cu": "INR",
                        "tn": f"Ord {order.order_number}"[:40],
                    }
                )
            else:
                linked_inv = (
                    self.db.query(Invoice)
                    .filter(Invoice.order_id == order.id, Invoice.tenant_id == tenant_id)
                    .first()
                )
                if linked_inv and base_url:
                    tok = create_public_invoice_token(linked_inv.id, tenant_id)
                    qr_data = f"{base_url.rstrip('/')}/api/v1/invoices/{linked_inv.id}/public-pdf?token={tok}&document_type=bill"
                else:
                    qr_data = f"ORDER:{order.order_number}|TOTAL:{total_dec:.2f}|STORE:{store_code or order.store_id}"

        from app.utils.thermal_printer import resolve_paper_width
        return {
            "order_id": order.id,
            "order_number": order.order_number,
            "doc_number_label": "Order No",
            "document_template": branding.document_template,
            "paper_width": resolve_paper_width(None, branding.document_template),
            "store_name": store_name,
            "branch_name": branch_name,
            "store_code": store_code,
            "store_address": store_address,
            "store_city": branding.city or (store.city if store else None),
            "store_state": branding.state or (store.state if store else None),
            "store_pincode": branding.pincode or (store.pincode if store else None),
            "store_phone": store_phone,
            "gstin": gstin,
            "logo_url": branding.logo_url,
            "currency_symbol": branding.currency_symbol or "₹",
            "date_format": branding.date_format or "DD/MM/YYYY",
            "time_format": branding.time_format or "12h",
            "footer_text": footer_text,
            "terms_and_conditions": branding.terms_and_conditions,
            "show_qr": branding.show_qr,
            "qr_data": qr_data,
            "cashier_name": cashier_name,
            "customer_name": customer_name,
            "customer_mobile": customer_phone,
            "customer_phone": customer_phone,
            "items": items_receipt,
            "subtotal": order.subtotal,
            "discount_amount": order.discount_amount,
            "total_mrp_savings": total_mrp_savings,
            "cgst_amount": order.cgst_amount,
            "sgst_amount": order.sgst_amount,
            "igst_amount": order.igst_amount,
            "tax_amount": order.tax_amount,
            "round_off": order.round_off,
            "total_amount": order.total_amount,
            "payment_status": order.payment_status,
            "payment_method": order.payment_method,
            "payment_modes": (
                [p.payment_method for p in payments]
                if payments
                else ([order.payment_method] if order.payment_method else ["UNPAID"])
            ),
            "paid_amount": paid_sum,
            "amount_tendered": sum(tendered_vals) if tendered_vals else None,
            "change_due": sum(change_vals) if change_vals else None,
            "transaction_id": txn_ids[0] if txn_ids else None,
            "created_at": order.created_at,
            "formatted_receipt": formatted_receipt,
        }

    def _generate_order_thermal_image(self, ctx: dict) -> bytes:
        from app.utils.thermal_printer import render_thermal_png
        return render_thermal_png(ctx)

    def _generate_order_thermal_html(self, ctx: dict, auto_print: bool = False) -> str:
        from app.utils.thermal_printer import render_thermal_html
        return render_thermal_html(ctx, auto_print=auto_print)

    def _generate_order_thermal_pdf(self, ctx: dict) -> bytes:
        from app.utils.thermal_printer import render_thermal_pdf
        return render_thermal_pdf(ctx, paper_width=ctx.get("paper_width"))

    @staticmethod
    def _build_order_qr_html(ctx: dict) -> str:
        if not ctx.get("show_qr", True) or not ctx.get("qr_data"):
            return ""
        try:
            import base64
            import io
            import qrcode as _qr_mod

            qr_obj = _qr_mod.QRCode(box_size=4, border=1)
            qr_obj.add_data(str(ctx["qr_data"]))
            qr_obj.make(fit=True)
            qr_img = qr_obj.make_image(fill_color="black", back_color="white")
            buf = io.BytesIO()
            qr_img.save(buf, format="PNG")
            qb64 = base64.b64encode(buf.getvalue()).decode("utf-8")
            cap = "Scan to Pay via UPI" if str(ctx["qr_data"]).startswith("upi://") else "Scan for Digital Order Receipt"
            return (
                f'<div style="text-align:center;margin:10px 0 4px;">'
                f'<img src="data:image/png;base64,{qb64}" alt="QR Code" style="width:110px;height:110px;" />'
                f'<div style="font-size:10px;color:#4b5563;margin-top:2px;">{cap}</div>'
                f"</div>"
            )
        except Exception:
            return ""

    def export_order_thermal(
        self,
        tenant_id: int,
        order_id: int,
        mode: Any = "preview",
        user: Optional[User] = None,
        base_url: Optional[str] = None,
        paper_width: Optional[str] = None,
    ) -> Response:
        from app.utils.thermal_printer import resolve_paper_width
        data = self.get_order_receipt(tenant_id, order_id, user=user, base_url=base_url)
        if paper_width:
            data["paper_width"] = resolve_paper_width(paper_width, data.get("document_template"))
        mode_val = str(getattr(mode, "value", mode) or "preview").lower().strip()
        ord_num = data.get("order_number", f"ORD-{order_id}")

        # 1. Preview mode (Default) -> Visual 80mm receipt PNG rendered directly in Swagger UI
        if mode_val == OrderThermalMode.preview.value:
            img_bytes = self._generate_order_thermal_image(data)
            return Response(
                content=img_bytes,
                media_type="image/png",
                headers={
                    "Content-Disposition": f"inline; filename=order_{ord_num}_thermal.png",
                    "X-Order-Print-Type": "80mm-PNG-Preview",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        # 2. View mode -> Inline styled HTML page with auto-print dialog
        if mode_val == OrderThermalMode.view.value:
            html_content = self._generate_order_thermal_html(data, auto_print=True)
            return HTMLResponse(
                content=html_content,
                status_code=200,
                headers={"Content-Disposition": f"inline; filename=order_{ord_num}_thermal.html"},
            )

        # 3. Download mode -> ESC/POS text file attachment download
        if mode_val == OrderThermalMode.download.value:
            text_payload = data["formatted_receipt"]
            return Response(
                content=text_payload.encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f"attachment; filename=order_{ord_num}_thermal.txt",
                    "X-Order-Print-Type": "ESC/POS",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        # 4. PDF mode -> 80mm Thermal Receipt PDF download
        if mode_val == OrderThermalMode.pdf.value:
            pdf_bytes = self._generate_order_thermal_pdf(data)
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f"attachment; filename=order_{ord_num}_thermal.pdf",
                    "X-Order-Print-Type": "80mm-PDF",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        # 5. HTML mode -> Styled raw HTML layout
        if mode_val == OrderThermalMode.html.value:
            html_content = self._generate_order_thermal_html(data, auto_print=False)
            return HTMLResponse(
                content=html_content,
                status_code=200,
                headers={"Content-Disposition": f"inline; filename=order_{ord_num}_thermal.html"},
            )

        # 6. JSON mode -> Structured JSON payload
        if mode_val == OrderThermalMode.json.value:
            return JSONResponse(content=OrderReceiptResponse.model_validate(data).model_dump(mode="json"))

        # 7. Text mode -> Raw ESC/POS text stream
        if mode_val == OrderThermalMode.text.value:
            return Response(
                content=data["formatted_receipt"].encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f"inline; filename=order_{ord_num}_thermal.txt",
                    "X-Order-Print-Type": "ESC/POS",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        raise AppException(f"Unsupported delivery mode: '{mode_val}'")

    @staticmethod
    def _sanitize_csv_cell(value: Any) -> Any:
        """Neutralize CSV formula injection and strip null bytes."""
        if isinstance(value, str):
            value = value.replace("\x00", "")
        return sanitize_csv_cell(value)

    def _resolve_real_export_context(
        self,
        tenant_id: int,
        store_id: Optional[int],
    ) -> dict[str, Any]:
        """Resolve actual Tenant, Store, and DocumentSetting details without mock Storefront fallbacks."""
        from app.models.document_setting import DocumentSetting
        from app.models.tenant import Tenant
        from app.schemas.document_setting import BrandingContext

        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        tenant_settings = tenant.settings if (tenant and isinstance(tenant.settings, dict)) else {}

        tenant_ds = (
            self.db.query(DocumentSetting)
            .filter(
                DocumentSetting.tenant_id == tenant_id,
                DocumentSetting.store_id.is_(None),
            )
            .first()
        )
        store_ds = None
        store_obj = None
        if store_id is not None:
            store_obj = (
                self.db.query(Store)
                .filter(Store.id == store_id, Store.tenant_id == tenant_id)
                .first()
            )
            store_ds = (
                self.db.query(DocumentSetting)
                .filter(
                    DocumentSetting.tenant_id == tenant_id,
                    DocumentSetting.store_id == store_id,
                )
                .first()
            )

        def _clean(val: Optional[str]) -> str:
            return str(val).strip() if val is not None and str(val).strip() else ""

        business_name = (
            _clean(getattr(store_ds, "business_name", None))
            or _clean(getattr(tenant_ds, "business_name", None))
            or _clean(getattr(tenant, "name", None))
        )
        if store_id is not None:
            s_name = _clean(getattr(store_obj, "name", None))
            s_code = _clean(getattr(store_obj, "code", None))
            store_label = f"{s_name} ({s_code})" if (s_name and s_code) else (s_name or f"Store #{store_id}")
        else:
            s_name = "All Stores"
            s_code = ""
            store_label = "All Stores"

        address = (
            _clean(getattr(store_obj, "address", None))
            or _clean(getattr(store_ds, "address", None))
            or _clean(getattr(tenant_ds, "address", None))
            or _clean(tenant_settings.get("address"))
        )
        phone = (
            _clean(getattr(store_obj, "phone", None))
            or _clean(getattr(store_ds, "phone", None))
            or _clean(getattr(tenant_ds, "phone", None))
            or _clean(tenant_settings.get("phone"))
        )
        email = (
            _clean(getattr(store_obj, "email", None))
            or _clean(getattr(store_ds, "email", None))
            or _clean(getattr(tenant_ds, "email", None))
            or _clean(tenant_settings.get("email"))
        )
        raw_gstin = (
            _clean(getattr(store_ds, "gstin", None))
            or _clean(getattr(store_obj, "gstin", None))
            or _clean(getattr(tenant_ds, "gstin", None))
            or _clean(tenant_settings.get("gstin"))
        )
        show_gstin = (
            bool(getattr(store_ds, "show_gstin", True))
            if store_ds is not None
            else (bool(getattr(tenant_ds, "show_gstin", True)) if tenant_ds is not None else True)
        )
        gstin = raw_gstin if show_gstin else ""
        footer_text = _clean(getattr(store_ds, "footer_text", None)) or _clean(getattr(tenant_ds, "footer_text", None))

        branding = BrandingContext(
            business_name=business_name,
            branch_name="" if store_id is None else s_name,
            branch_code=s_code,
            address=address,
            phone=phone,
            email=email,
            gstin=gstin,
            show_gstin=show_gstin,
            footer_text=footer_text,
        )

        return {
            "business_name": business_name,
            "store_label": store_label,
            "branding": branding,
        }

    @staticmethod
    def _build_orders_csv_bytes(
        headers: list[str],
        rows: list[list[Any]],
        *,
        business_name: str,
        store_label: str,
        generated_at_str: str,
        date_filter_str: str,
        status_filter_str: str,
        order_type_filter_str: str,
        total_records: int,
    ) -> bytes:
        """Build structured UTF-8 BOM CSV with title, metadata rows, blank separator, headings, and sanitized rows."""
        buf = StringIO()
        writer = csv.writer(buf)

        writer.writerow(["ORDERS MANAGEMENT REPORT"])
        writer.writerow(["Business Name", OrderService._sanitize_csv_cell(business_name or "N/A")])
        writer.writerow(["Store Name", OrderService._sanitize_csv_cell(store_label or "All Stores")])
        writer.writerow(["Generated Date/Time", generated_at_str])
        writer.writerow(["Applied Date Filters", date_filter_str])
        writer.writerow(["Applied Status Filter", status_filter_str])
        writer.writerow(["Order Type Filter", order_type_filter_str])
        writer.writerow(["Total Records", str(total_records)])
        writer.writerow([])
        writer.writerow([OrderService._sanitize_csv_cell(h) for h in headers])
        for row in rows:
            writer.writerow([OrderService._sanitize_csv_cell(cell) for cell in row])

        return buf.getvalue().encode("utf-8-sig")

    def export_orders(
        self,
        tenant_id: int,
        format: str = "excel",
        store_id: Optional[int] = None,
        status: Optional[str] = None,
        order_type: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
    ) -> tuple[BytesIO, str, str]:
        if not isinstance(format, str):
            raise AppException("Export format must be a string", status_code=422)
        f_clean = format.strip().lower()
        if not f_clean:
            raise AppException("Export format cannot be empty or whitespace", status_code=422)
        if f_clean not in {"excel", "csv"}:
            raise AppException(
                f"Unsupported export format: '{format}'. Supported formats are: excel, csv",
                status_code=422,
            )

        status, order_type = self._validate_order_filters(
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
        )

        orders = self.repo.list_orders_for_export(
            tenant_id=tenant_id,
            store_id=store_id,
            status=status,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
            limit=10000,
        )
        order_ids = [o.id for o in orders]
        paid_by_order = self.repo.get_paid_amounts_for_orders(tenant_id, order_ids)

        headers = [
            "Order ID",
            "Order Number",
            "Store Name",
            "Order Type",
            "Customer Name",
            "Customer Phone",
            "Order Date",
            "Order Status",
            "Payment Status",
            "Payment Method",
            "Items Count",
            "Subtotal",
            "Tax Amount",
            "Discount Amount",
            "Total Amount",
            "Paid Amount",
            "Balance Amount",
        ]

        excel_rows: list[list[Any]] = []
        csv_rows: list[list[Any]] = []
        for o in orders:
            store_name = o.store.name.strip() if (getattr(o, "store", None) and o.store.name) else ""
            customer_name = o.customer.name.strip() if (getattr(o, "customer", None) and o.customer.name) else ""
            customer_phone = o.customer.phone.strip() if (getattr(o, "customer", None) and o.customer.phone) else ""
            order_date_str = o.created_at.strftime("%Y-%m-%d %H:%M:%S") if o.created_at else ""

            subtotal_dec = Decimal(str(o.subtotal or 0)).quantize(Decimal("0.01"))
            tax_dec = Decimal(str(o.tax_amount or 0)).quantize(Decimal("0.01"))
            discount_dec = Decimal(str(o.discount_amount or 0)).quantize(Decimal("0.01"))
            total_dec = Decimal(str(o.total_amount or 0)).quantize(Decimal("0.01"))
            paid_dec = paid_by_order.get(o.id, Decimal("0.00")).quantize(Decimal("0.01"))
            balance_dec = max(Decimal("0.00"), total_dec - paid_dec).quantize(Decimal("0.01"))

            excel_rows.append([
                o.id,
                o.order_number,
                store_name,
                o.order_type or "",
                customer_name,
                customer_phone,
                order_date_str,
                o.status or "",
                o.payment_status or "",
                o.payment_method or "",
                len(o.items),
                float(subtotal_dec),
                float(tax_dec),
                float(discount_dec),
                float(total_dec),
                float(paid_dec),
                float(balance_dec),
            ])
            csv_rows.append([
                o.id,
                o.order_number,
                store_name,
                o.order_type or "",
                customer_name,
                customer_phone,
                order_date_str,
                o.status or "",
                o.payment_status or "",
                o.payment_method or "",
                len(o.items),
                f"{subtotal_dec:.2f}",
                f"{tax_dec:.2f}",
                f"{discount_dec:.2f}",
                f"{total_dec:.2f}",
                f"{paid_dec:.2f}",
                f"{balance_dec:.2f}",
            ])

        ctx = self._resolve_real_export_context(tenant_id=tenant_id, store_id=store_id)
        branding = ctx["branding"]
        generated_at_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
        if date_from and date_to:
            date_filter_str = f"{date_from.strftime('%Y-%m-%d %H:%M:%S')} to {date_to.strftime('%Y-%m-%d %H:%M:%S')}"
        elif date_from:
            date_filter_str = f"From {date_from.strftime('%Y-%m-%d %H:%M:%S')}"
        elif date_to:
            date_filter_str = f"Up to {date_to.strftime('%Y-%m-%d %H:%M:%S')}"
        else:
            date_filter_str = "All Dates"
        status_filter_str = status.replace("_", " ").title() if status else "All"
        order_type_filter_str = order_type.replace("_", " ").title() if order_type else "All"

        export_meta = {
            "Business Name": ctx["business_name"] or "N/A",
            "Store Name": ctx["store_label"],
            "Generated Date/Time": generated_at_str,
            "Applied Date Filters": date_filter_str,
            "Applied Status Filter": status_filter_str,
            "Order Type Filter": order_type_filter_str,
            "Total Records": len(orders),
        }

        if f_clean == "excel":
            from openpyxl.utils import get_column_letter

            wb = ExcelExportService().create_workbook(
                sheet_title="Orders",
                headers=headers,
                rows=excel_rows,
                branding=branding,
                metadata=export_meta,
            )
            ws = wb.active
            if headers and not excel_rows:
                ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"
            ws.freeze_panes = "A2"
            output = BytesIO()
            wb.save(output)
            output.seek(0)
            return (
                output,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "orders.xlsx",
            )

        csv_bytes = self._build_orders_csv_bytes(
            headers=headers,
            rows=csv_rows,
            business_name=ctx["business_name"],
            store_label=ctx["store_label"],
            generated_at_str=generated_at_str,
            date_filter_str=date_filter_str,
            status_filter_str=status_filter_str,
            order_type_filter_str=order_type_filter_str,
            total_records=len(orders),
        )
        bytes_output = BytesIO(csv_bytes)
        bytes_output.seek(0)
        return (
            bytes_output,
            "text/csv; charset=utf-8",
            "orders.csv",
        )

from app.services.customer_service import CustomerService
