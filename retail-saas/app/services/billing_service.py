import html
import io
import json
import re
from datetime import date, datetime
from decimal import Decimal
import logging
import threading
from typing import Any, Dict, List, Optional
from fastapi.responses import HTMLResponse, JSONResponse, Response

import boto3
from sqlalchemy import and_, func, or_, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, joinedload, selectinload

logger = logging.getLogger(__name__)

from app.core.config import get_settings
from app.core.exceptions import AppException, ConflictException, ForbiddenException, NotFoundException
from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.credit_note import CreditNote
from app.models.customer import Customer
from app.models.document_sequence import DocumentSequence
from app.models.inventory import Inventory, StockMovement
from app.models.invoice import Invoice
from app.models.invoice_item import InvoiceItem
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.payment import Payment
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.invoice_item_return import InvoiceItemReturn
from app.models.order_item_batch_allocation import OrderItemBatchAllocation
from app.models.refund import Refund
from app.models.store import Store
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.billing import (
    CreditNoteThermalMode,
    CreditNoteThermalResponse,
    InvoiceCreate,
    InvoicePreviewItemResponse,
    InvoicePreviewRequest,
    InvoicePreviewResponse,
    InvoiceThermalMode,
    InvoiceThermalResponse,
    PendingCartOrderRequest,
    PendingCartOrderResponse,
    PendingOrderCompleteRequest,
    PendingOrderFailRequest,
    PendingOrderFailResponse,
    PendingOrderStatusResponse,
    RefundThermalMode,
    RefundReceiptPdfMode,
    RefundThermalResponse,
)
from app.schemas.order import OrderCreate, OrderItemCreate
from app.services.audit_service import AuditService
from app.services.batch_allocation_service import BatchAllocationService
from app.services.cart_service import CartService
from app.services.inventory_service import InventoryService
from app.services.order_service import OrderService
from app.utils.constants import (
    InvoiceStatus,
    OrderStatus,
    PaymentStatus,
    RefundSettlementStatus,
    RefundStatus,
    StockMovementType,
)
from app.utils.gst_engine import aggregate_taxes, calculate_line_tax, resolve_gst_rate
from app.utils.pdf_generator import generate_invoice_pdf
from app.utils.thermal_printer import generate_thermal_payload
from app.utils.validators import validate_quantity_for_uom

settings = get_settings()

_refund_mutex = threading.Lock()
_return_mutex = threading.Lock()
_PENDING_ORDER_IDEMPOTENCY: dict[str, int] = {}


class BillingService:
    def __init__(self, db: Session):
        self.db = db

    def _queue_automatic_invoice_sms(self, invoice: Invoice) -> None:
        try:
            from app.services.sms_service import SMSService

            sms_service = SMSService(self.db)
            if not sms_service.is_automation_enabled(
                invoice.tenant_id,
                "auto_send_invoice",
                store_id=invoice.store_id,
            ):
                return
            sms_service.queue_invoice_sms(invoice)
        except Exception as exc:
            logger.warning("Could not queue invoice SMS: %s", exc)

    def _next_document_number(self, tenant_id: int, doc_type: str, prefix: str) -> str:
        year = datetime.utcnow().year
        bind = self.db.get_bind()
        if bind.dialect.name == "mysql":
            self.db.execute(
                text(
                    "INSERT INTO document_sequences (tenant_id, doc_type, year, last_number, created_at, updated_at) "
                    "VALUES (:tenant_id, :doc_type, :year, 0, NOW(), NOW()) "
                    "ON DUPLICATE KEY UPDATE id=id"
                ),
                {"tenant_id": tenant_id, "doc_type": doc_type, "year": year},
            )
            self.db.flush()
        else:
            self.db.execute(
                text(
                    "INSERT OR IGNORE INTO document_sequences (tenant_id, doc_type, year, last_number, created_at, updated_at) "
                    "VALUES (:tenant_id, :doc_type, :year, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"tenant_id": tenant_id, "doc_type": doc_type, "year": year},
            )
            self.db.flush()

        row = (
            self.db.query(DocumentSequence)
            .filter(
                DocumentSequence.tenant_id == tenant_id,
                DocumentSequence.doc_type == doc_type,
                DocumentSequence.year == year,
            )
            .with_for_update()
            .first()
        )
        if not row:
            row = DocumentSequence(
                tenant_id=tenant_id,
                doc_type=doc_type,
                year=year,
                last_number=0,
            )
            self.db.add(row)
            self.db.flush()

        while True:
            row.last_number += 1
            num = f"{prefix}-{year}-{row.last_number:06d}"
            if doc_type == "credit_note":
                from app.models.credit_note import CreditNote
                if self.db.query(CreditNote).filter(CreditNote.credit_note_no == num).first():
                    continue
            elif doc_type == "invoice":
                if (
                    self.db.query(Invoice)
                    .filter(
                        Invoice.tenant_id == tenant_id,
                        Invoice.invoice_number == num,
                    )
                    .first()
                ):
                    continue
            self.db.flush()
            return num

    def _generate_invoice_number(self, tenant_id: int, store_id: Optional[int] = None) -> str:
        from app.services.document_number_service import DocumentNumberService
        return DocumentNumberService(self.db).generate_invoice_number(
            tenant_id=tenant_id, store_id=store_id
        )

    def _generate_credit_note_number(self, tenant_id: int, store_id: Optional[int] = None) -> str:
        from app.services.document_number_service import DocumentNumberService
        return DocumentNumberService(self.db).generate_credit_note_number(
            tenant_id=tenant_id, store_id=store_id
        )

    def _credit_note_gst_breakdown(
        self, invoice: Invoice, refund_amount: Decimal
    ) -> dict[str, Decimal]:
        """Return exact invoice GST components on full-invoice refunds; never pro-rate mixed-rate partial refunds."""
        zero = Decimal("0.00")
        refund_dec = Decimal(str(refund_amount or 0)).quantize(Decimal("0.01"))
        inv_total = Decimal(str(getattr(invoice, "total_amount", None) or 0)).quantize(Decimal("0.01"))
        if inv_total <= zero or abs(refund_dec - inv_total) > Decimal("0.05"):
            return {
                "cgst_amount": zero,
                "sgst_amount": zero,
                "igst_amount": zero,
            }

        return {
            "cgst_amount": Decimal(str(getattr(invoice, "cgst_amount", None) or 0)).quantize(Decimal("0.01")),
            "sgst_amount": Decimal(str(getattr(invoice, "sgst_amount", None) or 0)).quantize(Decimal("0.01")),
            "igst_amount": Decimal(str(getattr(invoice, "igst_amount", None) or 0)).quantize(Decimal("0.01")),
        }

    def _gst_dict_serializable(self, gst: dict) -> dict:
        return {k: str(v) for k, v in gst.items()}

    def _invoice_pdf_items(self, invoice: Invoice, order: Optional[Order] = None) -> list[dict]:
        items = []

        for item in invoice.items or []:
            stored_name = getattr(item, "product_name", None)
            stored_hsn = getattr(item, "hsn_code", None)
            product = (
                self.db.query(Product)
                .filter(Product.id == item.product_id)
                .first()
                if getattr(item, "product_id", None)
                else None
            )
            mrp_val = getattr(product, "mrp", None) if product else None
            if mrp_val is None or Decimal(str(mrp_val)) < Decimal(str(item.unit_price or 0)):
                mrp_val = item.unit_price

            items.append(
                {
                    "product_name": stored_name or (product.name if product else "Item"),
                    "hsn_code": stored_hsn or (product.hsn_code if product else ""),
                    "quantity": item.quantity,
                    "mrp": mrp_val,
                    "unit_price": item.unit_price,
                    "discount_amount": item.discount_amount,
                    "gst_rate": item.gst_rate,
                    "gst_amount": item.gst_amount,
                    "cgst_amount": getattr(item, "cgst_amount", Decimal("0.00")) or Decimal("0.00"),
                    "sgst_amount": getattr(item, "sgst_amount", Decimal("0.00")) or Decimal("0.00"),
                    "igst_amount": getattr(item, "igst_amount", Decimal("0.00")) or Decimal("0.00"),
                    "total_amount": item.total_amount,
                }
            )

        if not items and order and getattr(order, "items", None):
            for oi in order.items:
                stored_name = getattr(oi, "product_name", None)
                product = (
                    self.db.query(Product)
                    .filter(Product.id == oi.product_id)
                    .first()
                )
                oi_discount = Decimal(str(getattr(oi, "discount_amount", None) or 0))
                oi_unit_price = Decimal(str(getattr(oi, "unit_price", None) or 0))
                oi_qty = Decimal(str(getattr(oi, "quantity", None) or 0))
                mrp_val = getattr(product, "mrp", None) if product else None
                if mrp_val is None or Decimal(str(mrp_val)) < oi_unit_price:
                    mrp_val = oi_unit_price
                fallback_total = (oi_unit_price * oi_qty) - oi_discount
                oi_total = getattr(oi, "total_amount", None)
                items.append(
                    {
                        "product_name": stored_name or (product.name if product else "Item"),
                        "hsn_code": product.hsn_code if product else "",
                        "quantity": oi.quantity,
                        "mrp": mrp_val,
                        "unit_price": oi_unit_price,
                        "discount_amount": oi_discount,
                        "gst_rate": Decimal(str(getattr(oi, "tax_rate", None) or 0)),
                        "gst_amount": Decimal(str(getattr(oi, "tax_amount", None) or 0)),
                        "cgst_amount": getattr(oi, "cgst_amount", Decimal("0.00")) or Decimal("0.00"),
                        "sgst_amount": getattr(oi, "sgst_amount", Decimal("0.00")) or Decimal("0.00"),
                        "igst_amount": getattr(oi, "igst_amount", Decimal("0.00")) or Decimal("0.00"),
                        "total_amount": Decimal(str(oi_total)) if oi_total is not None else fallback_total,
                    }
                )

        return items

    def _create_invoice_items_from_order(
        self, invoice: Invoice, order: Order, same_state: bool
    ) -> None:
        for order_item in order.items:
            product = (
                self.db.query(Product)
                .filter(Product.id == order_item.product_id)
                .first()
            )
            variant = None
            variant_id = getattr(order_item, "variant_id", None)
            if variant_id is not None:
                variant = (
                    self.db.query(ProductVariant)
                    .filter(
                        ProductVariant.id == variant_id,
                        ProductVariant.tenant_id == invoice.tenant_id,
                    )
                    .first()
                )

            gst_rate = (
                resolve_gst_rate(self.db, invoice.tenant_id, product)
                if product
                else order_item.tax_rate
            )

            tax = calculate_line_tax(
                Decimal(str(order_item.quantity)),
                order_item.unit_price,
                order_item.discount,
                gst_rate,
                same_state,
            )

            invoice.items.append(
                InvoiceItem(
                    product_id=order_item.product_id,
                    variant_id=variant_id,
                    product_name=product.name if product else (getattr(order_item, "product_name", "") or "Item"),
                    sku=(variant.sku if variant else (product.sku if product else "")) or "",
                    hsn_code=product.hsn_code if product else None,
                    unit=(product.unit if product else None) or "pcs",
                    quantity=Decimal(str(order_item.quantity)),
                    unit_price=order_item.unit_price,
                    discount_amount=order_item.discount,
                    gst_rate=gst_rate,
                    gst_amount=tax["gst_amount"],
                    cgst_amount=tax["cgst_amount"],
                    sgst_amount=tax["sgst_amount"],
                    igst_amount=tax["igst_amount"],
                    total_amount=tax["total_amount"],
                )
            )

    def create_invoice(
        self,
        tenant_id: int,
        order_id: int,
        same_state: bool = True,
        commit: bool = True,
    ) -> Invoice:
        order = (
            self.db.query(Order)
            .filter(
                Order.id == order_id,
                Order.tenant_id == tenant_id,
            )
            .first()
        )

        if not order:
            raise NotFoundException("Order not found")

        if order.status not in (
            OrderStatus.CONFIRMED.value,
            OrderStatus.DELIVERED.value,
        ):
            raise AppException(
                "Invoice can only be generated for confirmed orders"
            )

        existing = (
            self.db.query(Invoice)
            .filter(Invoice.order_id == order_id)
            .first()
        )

        if existing:
            if not existing.pdf_url:
                existing.pdf_url = f"/api/v1/invoices/{existing.id}/pdf"
            return existing

        from decimal import ROUND_HALF_UP

        if same_state:
            cgst_half = (order.tax_amount / Decimal("2")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            sgst_half = order.tax_amount - cgst_half

            gst = {
                "cgst_amount": cgst_half,
                "sgst_amount": sgst_half,
                "igst_amount": Decimal("0.00"),
            }
        else:
            gst = {
                "cgst_amount": Decimal("0.00"),
                "sgst_amount": Decimal("0.00"),
                "igst_amount": order.tax_amount,
            }

        initial_status = InvoiceStatus.ISSUED.value
        if getattr(order, "payment_status", None) == "paid":
            initial_status = "paid"

        invoice_number = self._generate_invoice_number(tenant_id, store_id=order.store_id)

        invoice = Invoice(
            tenant_id=tenant_id,
            store_id=order.store_id,
            order_id=order.id,
            invoice_number=invoice_number,
            status=initial_status,
            subtotal=order.subtotal,
            discount_amount=order.discount_amount,
            total_amount=order.total_amount,
            tax_breakdown=self._gst_dict_serializable(gst),
            **gst,
        )
        invoice._same_state = same_state

        self._create_invoice_items_from_order(
            invoice,
            order,
            same_state,
        )

        self.db.add(invoice)
        self.db.flush()
        if not invoice.pdf_url:
            invoice.pdf_url = f"/api/v1/invoices/{invoice.id}/pdf"
        if commit:
            self.db.commit()
            self.db.refresh(invoice)
            self._queue_automatic_invoice_sms(invoice)

        return invoice

    def _resolve_authorized_store(
        self,
        tenant_id: int,
        user_id: int,
        store_id: int,
        user: Optional[User] = None,
    ) -> User:
        if user is None:
            user = (
                self.db.query(User)
                .filter(User.id == user_id, User.tenant_id == tenant_id)
                .first()
            )

        if not user:
            raise ForbiddenException("Access denied: user context required")

        resolve_authorized_store_id(
            self.db,
            user,
            store_id,
            allow_tenant_default=False,
            require_active=True,
            missing_store_msg="Access denied: user has no assigned store",
            cross_store_msg="Access denied: cannot create invoice for another store",
            not_found_msg=f"Store {store_id} not found" if store_id is not None else "Store not found",
        )
        return user

    def _resolve_checkout_benefits(
        self,
        tenant_id: int,
        store_id: int,
        customer_id: Optional[int],
        gross_payable: Decimal,
        loyalty_points_requested: Optional[int] = None,
        credit_note_no: Optional[str] = None,
        credit_note_amount: Optional[Decimal] = None,
        user: Optional[User] = None,
    ) -> dict:
        from app.services.customer_service import CustomerService

        cust_svc = CustomerService(self.db)
        settings = cust_svc.get_loyalty_settings(tenant_id, store_id=store_id, user=user)

        loyalty_points_applied = 0
        loyalty_discount = Decimal("0.00")
        requested_pts = int(loyalty_points_requested or 0)

        if requested_pts > 0:
            if customer_id is None:
                raise AppException("Customer must be selected to redeem loyalty points", status_code=422)
            if not settings["enabled"]:
                raise AppException("Loyalty program is currently disabled", status_code=422)
            if requested_pts < int(settings["min_redeem_points"]):
                raise AppException(
                    f"Minimum {settings['min_redeem_points']} loyalty points required for redemption",
                    status_code=422,
                )
            customer = cust_svc.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
            available_pts = int(customer.loyalty_points or 0)
            if available_pts < requested_pts:
                raise AppException("Insufficient loyalty points", status_code=422)

            raw_disc = (Decimal(requested_pts) * Decimal(str(settings["redeem_value_per_point"]))).quantize(Decimal("0.01"))
            max_allowed_disc = (
                (gross_payable * Decimal(str(settings["max_redeem_percent"])) / Decimal("100.00"))
                .quantize(Decimal("0.01"))
            )
            loyalty_discount = min(raw_disc, max_allowed_disc, gross_payable)
            if loyalty_discount > Decimal("0.00"):
                redeem_unit = Decimal(str(settings["redeem_value_per_point"]))
                loyalty_points_applied = (
                    min(requested_pts, int((loyalty_discount / redeem_unit).to_integral_value()))
                    if redeem_unit > Decimal("0.00")
                    else requested_pts
                )

        remaining_after_loyalty = max(Decimal("0.00"), (gross_payable - loyalty_discount).quantize(Decimal("0.01")))
        cn_clean = credit_note_no.strip() if isinstance(credit_note_no, str) and credit_note_no.strip() else None
        cn_applied = Decimal("0.00")

        if cn_clean:
            cn_obj = (
                self.db.query(CreditNote)
                .filter(CreditNote.tenant_id == tenant_id, CreditNote.credit_note_no == cn_clean)
                .first()
            )
            if cn_obj is not None and (
                not bool(getattr(cn_obj, "is_redeemable", False))
                or getattr(cn_obj, "document_type", None) in ("gst_credit_note", "non_gst_credit_note")
            ):
                raise AppException(
                    "Credit Notes are non-redeemable tax/refund documents; use Customer Wallet store credit payment instead",
                    status_code=422,
                )
            cn_info = self.validate_credit_note(
                tenant_id,
                cn_clean,
                bill_amount=remaining_after_loyalty,
                user=user,
            )
            if not cn_info["valid"]:
                raise AppException(cn_info["message"], status_code=422)
            if cn_info.get("customer_id") is not None and customer_id is not None and cn_info["customer_id"] != customer_id:
                raise AppException("Credit note belongs to a different customer", status_code=422)

            max_cn = min(Decimal(str(cn_info["applicable_amount"])), remaining_after_loyalty)
            if credit_note_amount is not None:
                if credit_note_amount <= Decimal("0.00"):
                    raise AppException("credit_note_amount must be greater than zero", status_code=422)
                if credit_note_amount > Decimal(str(cn_info["balance_amount"])):
                    raise AppException("Requested credit_note_amount exceeds available credit note balance", status_code=422)
                cn_applied = min(Decimal(str(credit_note_amount)), remaining_after_loyalty).quantize(Decimal("0.01"))
            else:
                cn_applied = max_cn.quantize(Decimal("0.01"))

        net_payable = max(Decimal("0.00"), (remaining_after_loyalty - cn_applied).quantize(Decimal("0.01")))
        earn_per_pt = Decimal(str(settings["earn_amount_per_point"]))
        points_to_earn = (
            int(net_payable // earn_per_pt)
            if (customer_id is not None and settings["enabled"] and earn_per_pt > Decimal("0.00"))
            else 0
        )

        return {
            "loyalty_points_applied": loyalty_points_applied,
            "loyalty_discount": loyalty_discount,
            "credit_note_no": cn_clean,
            "credit_note_applied": cn_applied,
            "net_payable": net_payable,
            "loyalty_points_to_earn": points_to_earn,
        }

    def _apply_atomic_checkout_benefits(
        self,
        tenant_id: int,
        store_id: int,
        customer_id: Optional[int],
        invoice: Invoice,
        order_id: int,
        benefits: dict,
        user: Optional[User] = None,
    ) -> tuple[int, int, Decimal]:
        from types import SimpleNamespace
        from app.services.customer_service import CustomerService

        cust_svc = CustomerService(self.db)
        redeemed_pts = int(benefits.get("loyalty_points_applied") or 0)
        earned_pts = int(benefits.get("loyalty_points_to_earn") or 0)
        cn_no = benefits.get("credit_note_no")
        cn_applied = Decimal(str(benefits.get("credit_note_applied") or "0.00"))

        if redeemed_pts > 0 and customer_id is not None:
            cust_svc.redeem_loyalty_points(
                tenant_id,
                SimpleNamespace(
                    customer_id=customer_id,
                    points=redeemed_pts,
                    reason=f"POS checkout loyalty redemption for invoice {invoice.invoice_number}",
                ),
                user=user,
                store_id=store_id,
                invoice_id=invoice.id,
                commit=False,
            )

        if cn_no and cn_applied > Decimal("0.00"):
            self.redeem_credit_note(
                tenant_id,
                cn_no,
                cn_applied,
                invoice_id=invoice.id,
                order_id=order_id,
                notes=f"Redeemed on Invoice {invoice.invoice_number}",
                user=user,
                commit=False,
            )

        if earned_pts > 0 and customer_id is not None:
            cust_svc.earn_loyalty_points(
                tenant_id,
                SimpleNamespace(
                    customer_id=customer_id,
                    invoice_id=invoice.id,
                    points=earned_pts,
                    reason=f"POS checkout loyalty reward for invoice {invoice.invoice_number}",
                ),
                user=user,
                store_id=store_id,
                commit=False,
            )

        return redeemed_pts, earned_pts, cn_applied

    def _find_verified_webhook(
        self,
        tenant_id: int,
        order: Order,
        payment_rec: Optional[Payment],
        tx_ref: Optional[str] = None,
    ):
        from app.models.payment import PaymentWebhookLog

        candidates = [c for c in [tx_ref, getattr(payment_rec, "transaction_id", None), getattr(payment_rec, "gateway_transaction_id", None)] if c]
        logs = (
            self.db.query(PaymentWebhookLog)
            .filter(PaymentWebhookLog.tenant_id == tenant_id)
            .order_by(PaymentWebhookLog.id.desc())
            .limit(50)
            .all()
        )
        verified_statuses = {"processed", "verified", "captured", "paid", "success"}
        for log in logs:
            st = (log.status or "").strip().lower()
            ev = (log.event_type or "").strip().lower()
            is_success_event = st in verified_statuses or any(k in ev for k in ("captured", "paid", "succeeded", "verified"))
            if not is_success_event:
                continue
            if log.transaction_id and log.transaction_id in candidates:
                return log
            if order.order_number and log.payload and order.order_number in log.payload:
                return log
        return None

    def _validate_non_cash_completion_proof(
        self,
        tenant_id: int,
        order: Order,
        payment_rec: Optional[Payment],
        payment_method: str,
        tx_ref: Optional[str],
        verified_webhook: Optional[Any],
    ) -> None:
        method = (payment_method or "upi").strip().lower()
        if method == "cash":
            return
        if verified_webhook is not None or (payment_rec is not None and (payment_rec.status or "").lower() == "completed"):
            return

        effective_ref = (tx_ref or (getattr(payment_rec, "transaction_id", None) if payment_rec else None) or "").strip()
        if not effective_ref:
            raise AppException(
                "UPI/Card payment verification required: provide a valid UTR/transaction reference or wait for webhook settlement confirmation",
                status_code=422,
            )
        if len(effective_ref) < 6 or not re.fullmatch(r"[A-Za-z0-9._:/-]+", effective_ref):
            raise AppException("Invalid UPI/Card transaction reference format", status_code=422)
        if effective_ref.lower() in {"test", "dummy", "string", "sample", "verified", "pending"} or re.fullmatch(r"POS-UPI-\d{1,6}", effective_ref, re.IGNORECASE):
            raise AppException(
                "Client placeholder transaction reference is not accepted; provide an authentic UTR/RRN or verify via gateway",
                status_code=422,
            )

    def preview_invoice(
        self,
        tenant_id: int,
        user_id: int,
        data: InvoicePreviewRequest,
        user: Optional[User] = None,
    ) -> InvoicePreviewResponse:
        """Preview invoice calculations, GST breakdown, and live store stock when product IDs are added."""
        self._resolve_authorized_store(tenant_id, user_id, data.store_id, user=user)

        order_svc = OrderService(self.db)
        store_obj = order_svc._get_store(tenant_id, data.store_id)
        cust_obj = None
        if data.customer_id is not None:
            cust_obj = order_svc._get_customer(tenant_id, data.customer_id)

        preview_items: list[InvoicePreviewItemResponse] = []
        line_taxes: list[dict] = []
        all_in_stock = True

        for item in data.items:
            prod = (
                self.db.query(Product)
                .filter(
                    Product.id == item.product_id,
                    Product.tenant_id == tenant_id,
                )
                .first()
            )
            if not prod:
                raise NotFoundException(f"Product ID {item.product_id} not found")
            if hasattr(prod, "is_active") and not prod.is_active:
                raise AppException(f"Product {prod.id} is inactive")
            if (
                getattr(prod, "track_expiry", False)
                and not getattr(prod, "track_batch", False)
                and getattr(prod, "expiry_date", None)
                and prod.expiry_date < date.today()
            ):
                raise AppException(f"Product {prod.id} has expired")

            variant = None
            if item.variant_id is not None:
                variant = (
                    self.db.query(ProductVariant)
                    .filter(
                        ProductVariant.id == item.variant_id,
                        ProductVariant.tenant_id == tenant_id,
                    )
                    .first()
                )
                if not variant:
                    raise NotFoundException(f"ProductVariant {item.variant_id} not found")
                if variant.product_id != prod.id:
                    raise AppException(f"ProductVariant {item.variant_id} does not belong to product {prod.id}")
                if hasattr(variant, "is_active") and not variant.is_active:
                    raise AppException(f"ProductVariant {item.variant_id} is inactive")

            if item.unit_price is not None:
                unit_price = item.unit_price
            elif variant is not None and variant.selling_price is not None:
                unit_price = variant.selling_price
            else:
                unit_price = getattr(prod, "selling_price", None) or getattr(prod, "price", Decimal("0.00"))

            discount = item.discount or Decimal("0.00")
            gst_rate = (
                Decimal(str(data.gst_rate_override))
                if getattr(data, "gst_rate_override", None) is not None
                else resolve_gst_rate(self.db, tenant_id, prod)
            )
            try:
                tax = calculate_line_tax(
                    Decimal(str(item.quantity)),
                    unit_price,
                    discount,
                    gst_rate,
                    data.same_state,
                )
            except ValueError as exc:
                raise AppException(str(exc)) from exc

            from app.services.product_service import get_pos_sellable_stock

            avail_stock = get_pos_sellable_stock(
                self.db,
                tenant_id=tenant_id,
                store_id=data.store_id,
                product=prod,
                variant_id=item.variant_id,
            )
            sufficient = avail_stock >= Decimal(str(item.quantity))
            if not sufficient:
                all_in_stock = False

            line_taxes.append(tax)
            preview_items.append(
                InvoicePreviewItemResponse(
                    product_id=prod.id,
                    variant_id=variant.id if variant else None,
                    variant_name=variant.variant_name if variant else None,
                    product_name=prod.name,
                    sku=(variant.sku if variant else prod.sku) or "",
                    barcode=(variant.barcode if variant and variant.barcode else prod.barcode),
                    hsn_code=prod.hsn_code,
                    unit=getattr(prod, "unit", None) or "pcs",
                    mrp=getattr(prod, "mrp", Decimal("0.00")) or Decimal("0.00"),
                    quantity=item.quantity,
                    unit_price=unit_price,
                    discount_amount=discount,
                    taxable_amount=tax["taxable_amount"],
                    gst_rate=tax["gst_rate"],
                    gst_amount=tax["gst_amount"],
                    cgst_amount=tax["cgst_amount"],
                    sgst_amount=tax["sgst_amount"],
                    igst_amount=tax["igst_amount"],
                    total_amount=tax["total_amount"],
                    available_stock=avail_stock,
                    is_stock_sufficient=sufficient,
                )
            )

        totals = aggregate_taxes(line_taxes)
        subtotal = totals["subtotal"]

        order_discount = Decimal("0.00")
        resolved_coupon = None
        if data.coupon_code:
            coupon = order_svc._validate_coupon(
                tenant_id=tenant_id,
                coupon_code=data.coupon_code,
                order_amount=subtotal,
            )
            order_discount = order_svc._calculate_coupon_discount(coupon, subtotal)
            resolved_coupon = coupon.code
        elif data.discount_amount:
            order_discount = order_svc._calculate_order_discount(subtotal, data.discount_amount)

        grand_total = max(Decimal("0.00"), (totals["grand_total"] - order_discount).quantize(Decimal("0.01")))

        benefits = self._resolve_checkout_benefits(
            tenant_id=tenant_id,
            store_id=data.store_id,
            customer_id=data.customer_id,
            gross_payable=grand_total,
            loyalty_points_requested=getattr(data, "loyalty_points", 0),
            credit_note_no=getattr(data, "credit_note_no", None),
            user=user,
        )

        addr_parts = [p for p in [store_obj.address, store_obj.city, store_obj.state, store_obj.pincode] if p]
        store_upi_id = (getattr(store_obj, "upi_id", None) or "").strip() or None
        store_payee = (getattr(store_obj, "upi_payee_name", None) or "").strip() or store_obj.name
        if not store_upi_id:
            from app.models.whatsapp import WhatsAppSetting
            wa_cfg = (
                self.db.query(WhatsAppSetting)
                .filter(
                    WhatsAppSetting.tenant_id == tenant_id,
                    WhatsAppSetting.store_id == store_obj.id,
                )
                .first()
            )
            if wa_cfg and getattr(wa_cfg, "upi_vpa", None):
                store_upi_id = wa_cfg.upi_vpa.strip() or None

        from app.services.document_settings_service import DocumentSettingsService
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_obj.id,
        )
        effective_store_gstin = branding.gstin if branding.show_gstin else None

        return InvoicePreviewResponse(
            store_id=data.store_id,
            customer_id=data.customer_id,
            same_state=data.same_state,
            coupon_code=resolved_coupon,
            subtotal=subtotal,
            discount_amount=order_discount,
            gst_amount=totals["gst_amount"],
            cgst_amount=totals["cgst_amount"],
            sgst_amount=totals["sgst_amount"],
            igst_amount=totals["igst_amount"],
            grand_total=grand_total,
            all_items_in_stock=all_in_stock,
            items=preview_items,
            store_name=branding.business_name or store_obj.name,
            store_address=branding.address or (", ".join(addr_parts) if addr_parts else None),
            store_phone=branding.phone or store_obj.phone,
            store_gstin=effective_store_gstin,
            store_state=store_obj.state,
            store_upi_id=store_upi_id or branding.upi_id,
            store_upi_payee_name=store_payee or branding.upi_payee_name,
            customer_name=cust_obj.name if cust_obj else None,
            customer_phone=cust_obj.phone if cust_obj else None,
            customer_gstin=getattr(cust_obj, "gstin", None) if cust_obj else None,
            customer_address=cust_obj.address if cust_obj else None,
            place_of_supply=store_obj.state,
            bill_date=date.today().isoformat(),
            loyalty_points_applied=benefits["loyalty_points_applied"],
            loyalty_discount=benefits["loyalty_discount"],
            credit_note_no=benefits["credit_note_no"],
            credit_note_applied=benefits["credit_note_applied"],
            net_payable=benefits["net_payable"],
            loyalty_points_to_earn=benefits["loyalty_points_to_earn"],
        )

    def _resolve_pos_shift_id(
        self,
        tenant_id: int,
        store_id: Optional[int],
        requested_shift_id: Optional[int],
        user: Optional[User],
    ) -> Optional[int]:
        """Validate explicit shift_id against tenant/store or auto-attach caller's open shift."""
        from app.models.pos_shift import POSShift

        if requested_shift_id is not None:
            shift_obj = (
                self.db.query(POSShift)
                .filter(
                    POSShift.id == requested_shift_id,
                    POSShift.tenant_id == tenant_id,
                )
                .first()
            )
            if not shift_obj or (store_id is not None and shift_obj.store_id != store_id):
                raise NotFoundException("POS shift not found for this store")
            if (shift_obj.status or "").strip().lower() != "open":
                raise AppException("Selected POS shift is closed")
            return shift_obj.id

        if user:
            try:
                active_shift = (
                    self.db.query(POSShift)
                    .filter(
                        POSShift.tenant_id == tenant_id,
                        POSShift.cashier_id == user.id,
                        POSShift.store_id == store_id,
                        POSShift.status == "open",
                    )
                    .first()
                )
                if active_shift:
                    return active_shift.id
            except Exception:
                return None

        return None

    @staticmethod
    def _resolve_cash_tender_fields(
        payment_mode: str,
        amount: Decimal,
        amount_tendered: Optional[Decimal],
        change_due: Optional[Decimal],
    ) -> tuple[Optional[Decimal], Optional[Decimal]]:
        """Validate cash amount_tendered >= amount and verify/compute change_due."""
        if (payment_mode or "").strip().lower() == "cash" and amount_tendered is not None:
            if amount_tendered < amount:
                raise AppException(
                    f"Cash tendered ({amount_tendered}) cannot be less than payable amount ({amount})"
                )
            computed_change = (amount_tendered - amount).quantize(Decimal("0.01"))
            if change_due is not None and Decimal(str(change_due)).quantize(Decimal("0.01")) != computed_change:
                raise AppException(
                    f"Provided change_due ({change_due}) does not match calculated change ({computed_change})"
                )
            change_due = computed_change
        return amount_tendered, change_due

    def _deduct_wallet_for_payments(
        self,
        *,
        tenant_id: int,
        store_id: Optional[int],
        customer_id: Optional[int],
        invoice: Invoice,
        order: Optional[Order],
        payment_records: list[Payment],
        user: Optional[User] = None,
    ) -> None:
        wallet_entries = [
            (idx, p)
            for idx, p in enumerate(payment_records)
            if (getattr(p, "payment_method", "") or "").strip().lower() == "wallet"
        ]
        if not wallet_entries:
            return
        if not customer_id:
            raise AppException(
                "Registered customer is required for wallet / store credit payment",
                status_code=422,
            )
        from app.services.customer_service import CustomerService
        cust_svc = CustomerService(self.db)
        for idx, p_rec in wallet_entries:
            tx_ref = (getattr(p_rec, "transaction_id", None) or "").strip() or f"INV-{invoice.invoice_number}-WLT-{idx + 1}"
            p_rec.transaction_id = tx_ref
            cust_svc.apply_wallet_debit(
                tenant_id=tenant_id,
                customer_id=customer_id,
                amount=Decimal(str(p_rec.amount)).quantize(Decimal("0.01")),
                reference_no=tx_ref,
                remarks=f"Store credit wallet payment for invoice {invoice.invoice_number}",
                invoice_id=invoice.id,
                order_id=order.id if order else invoice.order_id,
                user=user,
                store_id=store_id,
                commit=False,
                enforce_store_access=False,
            )

    def create_invoice_from_cart(
        self,
        tenant_id: int,
        user_id: int,
        data: InvoiceCreate,
        user: Optional[User] = None,
    ) -> Invoice:
        user = self._resolve_authorized_store(tenant_id, user_id, data.store_id, user=user)

        # Step 0: Check idempotency key if provided
        idempotency_key = getattr(data, "idempotency_key", None)
        redis_client = None
        if idempotency_key:
            try:
                from app.core.redis_client import get_redis
                redis_client = get_redis()
                if redis_client:
                    cached_inv_id = redis_client.get(f"idempotency:invoice:{tenant_id}:{idempotency_key}")
                    if cached_inv_id:
                        if isinstance(cached_inv_id, bytes):
                            cached_inv_id = cached_inv_id.decode("utf-8")
                        existing = (
                            self.db.query(Invoice)
                            .filter(Invoice.id == int(cached_inv_id), Invoice.tenant_id == tenant_id)
                            .first()
                        )
                        if existing:
                            existing.idempotency_key = idempotency_key
                            existing.idempotent_replay = True
                            return existing
            except Exception:
                pass

        effective_shift_id = self._resolve_pos_shift_id(
            tenant_id=tenant_id,
            store_id=data.store_id,
            requested_shift_id=getattr(data, "shift_id", None),
            user=user,
        )

        order_svc = OrderService(self.db)

        if data.items:
            items = []
            for item in data.items:
                prod = (
                    self.db.query(Product)
                    .filter(
                        Product.id == item.product_id,
                        Product.tenant_id == tenant_id,
                    )
                    .first()
                )
                if not prod:
                    raise NotFoundException(f"Product ID {item.product_id} not found")
                if hasattr(prod, "is_active") and not prod.is_active:
                    raise AppException(f"Product {prod.id} is inactive")
                if (
                    getattr(prod, "track_expiry", False)
                    and not getattr(prod, "track_batch", False)
                    and getattr(prod, "expiry_date", None)
                    and prod.expiry_date < date.today()
                ):
                    raise AppException(f"Product {prod.id} has expired")

                variant = None
                variant_id = getattr(item, "variant_id", None)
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
                    if variant.product_id != prod.id:
                        raise AppException(f"ProductVariant {variant_id} does not belong to product {prod.id}")
                    if hasattr(variant, "is_active") and not variant.is_active:
                        raise AppException(f"ProductVariant {variant_id} is inactive")

                unit_price = item.unit_price
                if unit_price is None:
                    if variant is not None and variant.selling_price is not None:
                        unit_price = variant.selling_price
                    else:
                        unit_price = getattr(prod, "selling_price", None) or getattr(prod, "price", Decimal("0.00"))

                items.append(
                    OrderItemCreate(
                        product_id=item.product_id,
                        variant_id=variant_id,
                        quantity=item.quantity,
                        unit_price=unit_price,
                        discount=item.discount or Decimal("0.00"),
                    )
                )

            order_create_payload = OrderCreate(
                store_id=data.store_id,
                customer_id=data.customer_id,
                order_type="pos",
                discount_amount=getattr(data, "discount_amount", None) or Decimal("0.00"),
                coupon_code=getattr(data, "coupon_code", None),
                same_state=data.same_state,
                items=items,
            )
            is_cart_checkout = False
        else:
            cart_svc = CartService(self.db)
            cart = cart_svc.get_cart(tenant_id, user_id, store_id=data.store_id)

            if not cart.get("items"):
                raise AppException("Cart is empty. Provide 'items' in request body or add items to cart.")

            if cart.get("store_id") != data.store_id:
                raise AppException("Cart store does not match request")

            cart_pids = [int(item["product_id"]) for item in cart["items"]]
            prod_rows = (
                self.db.query(Product)
                .filter(Product.tenant_id == tenant_id, Product.id.in_(cart_pids))
                .all()
            ) if cart_pids else []
            prod_map = {p.id: p for p in prod_rows}

            items = []
            for item in cart["items"]:
                prod = prod_map.get(int(item["product_id"]))
                prod_unit = getattr(prod, "unit", "pcs") if prod else "pcs"
                try:
                    qty_dec = validate_quantity_for_uom(
                        item["quantity"],
                        unit=prod_unit,
                        field_name=f"Cart item quantity (product {item['product_id']})",
                        allow_zero=False,
                        max_value=Decimal("10000"),
                    )
                except ValueError as exc:
                    raise AppException(str(exc), status_code=422) from exc

                items.append(
                    OrderItemCreate(
                        product_id=item["product_id"],
                        variant_id=item.get("variant_id"),
                        quantity=qty_dec,
                        unit_price=Decimal(item["unit_price"]),
                        discount=Decimal(item.get("discount", "0")),
                    )
                )

            order_create_payload = OrderCreate(
                store_id=data.store_id,
                customer_id=data.customer_id or cart.get("customer_id"),
                order_type="pos",
                discount_amount=Decimal(cart.get("discount_amount", "0")),
                coupon_code=cart.get("coupon_code"),
                same_state=data.same_state,
                items=items,
            )
            is_cart_checkout = True

        try:
            # Step 1: Create draft order with commit=False (calculates line taxes & totals)
            order = order_svc.create_order(
                tenant_id,
                user_id,
                order_create_payload,
                commit=False,
            )

            # Step 2: Resolve atomic checkout benefits (loyalty + credit note) and validate tender BEFORE inventory mutations!
            has_benefit_params = bool(
                getattr(data, "loyalty_points_redeemed", None)
                or getattr(data, "credit_note_no", None)
            )
            benefits = self._resolve_checkout_benefits(
                tenant_id=tenant_id,
                store_id=data.store_id,
                customer_id=order.customer_id,
                gross_payable=order.total_amount,
                loyalty_points_requested=getattr(data, "loyalty_points_redeemed", None),
                credit_note_no=getattr(data, "credit_note_no", None),
                credit_note_amount=getattr(data, "credit_note_amount", None),
                user=user,
            )
            expected_payable = benefits["net_payable"]

            payment_records: list[Payment] = []
            if data.payments:
                total_paid = sum(
                    (p.amount for p in data.payments),
                    Decimal("0"),
                )

                valid_match = (
                    total_paid == expected_payable
                    if has_benefit_params
                    else total_paid == order.total_amount
                )
                if not valid_match:
                    target_amt = expected_payable if has_benefit_params else order.total_amount
                    raise AppException(
                        f"Payment total ({total_paid}) must match order total ({target_amt})"
                    )

                for payment in data.payments:
                    amount_tendered, change_due = self._resolve_cash_tender_fields(
                        payment.payment_mode,
                        payment.amount,
                        payment.amount_tendered,
                        payment.change_due,
                    )

                    payment_records.append(
                        Payment(
                            tenant_id=tenant_id,
                            order_id=order.id,
                            shift_id=effective_shift_id,
                            customer_id=order.customer_id,
                            payment_method=payment.payment_mode,
                            amount=payment.amount,
                            amount_tendered=amount_tendered,
                            change_due=change_due,
                            transaction_id=payment.transaction_reference,
                            status=PaymentStatus.COMPLETED.value,
                            paid_at=datetime.utcnow(),
                        )
                    )

            # Step 3: Confirm order (allocates batches & deducts inventory) with commit=False
            order = order_svc.confirm_order(
                tenant_id,
                order.id,
                user=user,
                commit=False,
            )

            # Step 4: Create invoice with commit=False
            invoice = self.create_invoice(
                tenant_id,
                order.id,
                data.same_state,
                commit=False,
            )

            # Step 5: Update invoice status, link payments, and apply atomic credit-note & loyalty operations
            if data.payments or (has_benefit_params and expected_payable == Decimal("0.00")):
                paid_sum = sum((p.amount for p in payment_records), Decimal("0.00"))
                benefit_settled = Decimal(str(benefits.get("credit_note_applied") or 0)) + Decimal(str(benefits.get("loyalty_discount") or 0))
                settled_sum = paid_sum + benefit_settled
                invoice_total = Decimal(str(invoice.total_amount or 0))
                if settled_sum >= invoice_total and (invoice_total > 0 or benefit_settled > 0):
                    invoice.status = "paid"
                    order.payment_status = "paid"
                elif settled_sum > 0:
                    invoice.status = "partial"
                    order.payment_status = "partial"
                else:
                    invoice.status = "unpaid"
                    order.payment_status = "unpaid"
                if data.payments:
                    order.payment_method = (
                        data.payments[0].payment_mode
                        if len(data.payments) == 1
                        else "split"
                    )
                elif benefits["credit_note_applied"] > Decimal("0.00"):
                    order.payment_method = "store_credit"
                else:
                    order.payment_method = "loyalty"

                for p_rec in payment_records:
                    p_rec.invoice_id = invoice.id
                    self.db.add(p_rec)
                    if p_rec.payment_method and p_rec.payment_method.lower() in ("credit", "khata", "customer_credit"):
                        if not order.customer_id:
                            raise AppException("Customer must be selected for credit purchases")
                        from app.services.customer_service import CustomerService
                        CustomerService(self.db).record_credit_purchase(
                            tenant_id=tenant_id,
                            customer_id=order.customer_id,
                            amount=p_rec.amount,
                            invoice_number=invoice.invoice_number,
                            commit=False,
                        )

                self._deduct_wallet_for_payments(
                    tenant_id=tenant_id,
                    store_id=data.store_id,
                    customer_id=order.customer_id,
                    invoice=invoice,
                    order=order,
                    payment_records=payment_records,
                    user=user,
                )

            redeemed_pts, earned_pts, cn_applied = self._apply_atomic_checkout_benefits(
                tenant_id=tenant_id,
                store_id=data.store_id,
                customer_id=order.customer_id,
                invoice=invoice,
                order_id=order.id,
                benefits=benefits,
                user=user,
            )
            self.db.flush()

            # Step 6: Audit log
            audit_meta = {
                "invoice_number": invoice.invoice_number,
                "order_id": order.id,
                "total_amount": str(invoice.total_amount),
            }
            if effective_shift_id:
                audit_meta["shift_id"] = effective_shift_id
            if idempotency_key:
                audit_meta["idempotency_key"] = idempotency_key

            AuditService(self.db).log(
                tenant_id,
                user_id,
                "invoice_created",
                "invoice",
                invoice.id,
                audit_meta,
            )

            # Step 7: Clear cart if cart checkout
            if is_cart_checkout:
                CartService(self.db).clear_cart(
                    tenant_id,
                    user_id,
                    store_id=data.store_id,
                )

            # Step 8: Single, atomic commit of all changes
            self.db.commit()
            self.db.refresh(invoice)

            # Step 9: Asynchronous WhatsApp Invoice dispatch
            try:
                from app.tasks.whatsapp_tasks import send_whatsapp_invoice_task
                send_whatsapp_invoice_task.delay(
                    tenant_id=tenant_id,
                    invoice_id=invoice.id,
                )
            except Exception as exc:
                logger.warning('Could not queue WhatsApp invoice dispatch: %s', exc)

            self._queue_automatic_invoice_sms(invoice)

            if idempotency_key and redis_client:
                try:
                    redis_client.setex(f"idempotency:invoice:{tenant_id}:{idempotency_key}", 86400, str(invoice.id))
                except Exception:
                    pass

            result_inv = (
                self.db.query(Invoice)
                .options(
                    selectinload(Invoice.items).joinedload(InvoiceItem.product),
                    selectinload(Invoice.items).joinedload(InvoiceItem.variant_rel),
                    selectinload(Invoice.payments),
                )
                .filter(Invoice.id == invoice.id)
                .first()
                or invoice
            )
            result_inv.loyalty_points_redeemed = redeemed_pts
            result_inv.loyalty_points_earned = earned_pts
            result_inv.credit_note_applied_amount = cn_applied
            result_inv.idempotency_key = idempotency_key
            result_inv.idempotent_replay = False
            return result_inv

        except Exception:
            self.db.rollback()
            raise

    def create_pending_order_from_cart(
        self,
        tenant_id: int,
        user_id: int,
        data: PendingCartOrderRequest,
        user: Optional[User] = None,
    ) -> PendingCartOrderResponse:
        """Create an idempotent pending POS Order + Payment and return a store-specific UPI QR before final payment verification."""
        user = self._resolve_authorized_store(tenant_id, user_id, data.store_id, user=user)
        order_svc = OrderService(self.db)
        cart_svc = CartService(self.db)

        idempotency_key = (data.idempotency_key or "").strip() or None
        idem_cache_key = f"idempotency:pending_order:{tenant_id}:{idempotency_key}" if idempotency_key else None
        redis_client = None
        cached_ord_id = None
        if idem_cache_key:
            try:
                from app.core.redis_client import get_redis
                redis_client = get_redis()
                if redis_client:
                    cached_ord_id = redis_client.get(idem_cache_key)
                    if isinstance(cached_ord_id, bytes):
                        cached_ord_id = cached_ord_id.decode("utf-8")
            except Exception:
                pass
            if not cached_ord_id:
                cached_ord_id = _PENDING_ORDER_IDEMPOTENCY.get(idem_cache_key)
            if cached_ord_id:
                existing_ord = (
                    self.db.query(Order)
                    .filter(Order.id == int(cached_ord_id), Order.tenant_id == tenant_id)
                    .first()
                )
                if existing_ord and existing_ord.status not in (OrderStatus.CANCELLED.value,):
                    from app.services.payment_service import PaymentService
                    existing_pmt = (
                        self.db.query(Payment)
                        .filter(Payment.order_id == existing_ord.id, Payment.tenant_id == tenant_id)
                        .order_by(Payment.id.desc())
                        .first()
                    )
                    qr_info = PaymentService(self.db, tenant_id).generate_qr_payload(
                        existing_ord.id,
                        upi_id=data.upi_id,
                        user=user,
                    )
                    if existing_ord.status == OrderStatus.PENDING.value and existing_pmt:
                        cart_svc.set_pending_order(
                            tenant_id,
                            user_id,
                            existing_ord.store_id,
                            existing_ord.id,
                            existing_ord.order_number,
                            existing_pmt.id,
                        )
                    return PendingCartOrderResponse(
                        order_id=existing_ord.id,
                        order_number=existing_ord.order_number,
                        store_id=existing_ord.store_id,
                        customer_id=existing_ord.customer_id,
                        status=existing_ord.status,
                        payment_status=existing_ord.payment_status,
                        payment_id=existing_pmt.id if existing_pmt else 0,
                        payment_method=existing_ord.payment_method or data.payment_method,
                        subtotal=existing_ord.subtotal,
                        discount_amount=existing_ord.discount_amount,
                        tax_amount=existing_ord.tax_amount,
                        total_amount=existing_ord.total_amount,
                        upi_id=qr_info["upi_id"],
                        payee_name=qr_info.get("payee_name") or "Retail Store",
                        qr_payload=qr_info["qr_payload"],
                        qr_code_base64=qr_info["qr_code_base64"],
                        qr_url=f"/api/v1/payments/qr/{existing_ord.id}?mode=preview",
                    )

        if data.items:
            items = []
            for item in data.items:
                prod = (
                    self.db.query(Product)
                    .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                    .first()
                )
                if not prod:
                    raise NotFoundException(f"Product ID {item.product_id} not found")
                if hasattr(prod, "is_active") and not prod.is_active:
                    raise AppException(f"Product {prod.id} is inactive")
                unit_price = item.unit_price
                if unit_price is None:
                    unit_price = getattr(prod, "selling_price", None) or getattr(prod, "price", Decimal("0.00"))
                items.append(
                    OrderItemCreate(
                        product_id=item.product_id,
                        variant_id=getattr(item, "variant_id", None),
                        quantity=item.quantity,
                        unit_price=unit_price,
                        discount=item.discount or Decimal("0.00"),
                    )
                )
            order_payload = OrderCreate(
                store_id=data.store_id,
                customer_id=data.customer_id,
                order_type="pos",
                discount_amount=data.discount_amount or Decimal("0.00"),
                coupon_code=data.coupon_code,
                same_state=data.same_state,
                items=items,
            )
            notes_prefix = data.notes or "POS pending order"
        else:
            cart = cart_svc.get_cart(tenant_id, user_id, store_id=data.store_id)
            if not cart.get("items"):
                raise AppException("Cart is empty. Add items to cart or provide items in request.")
            if cart.get("store_id") != data.store_id:
                raise AppException("Cart store does not match request")

            stock_check = cart_svc.validate_stock(tenant_id, user_id, store_id=data.store_id)
            if not stock_check.get("is_valid"):
                bad = [i for i in stock_check.get("items", []) if not i.get("is_sufficient")]
                first_bad = bad[0] if bad else {}
                raise AppException(
                    f"Insufficient stock for product '{first_bad.get('product_name', 'Item')}' in selected store"
                )

            items = [
                OrderItemCreate(
                    product_id=item["product_id"],
                    variant_id=item.get("variant_id"),
                    quantity=int(Decimal(item["quantity"])),
                    unit_price=Decimal(item["unit_price"]),
                    discount=Decimal(item.get("discount", "0")),
                )
                for item in cart["items"]
            ]
            order_payload = OrderCreate(
                store_id=data.store_id,
                customer_id=data.customer_id or cart.get("customer_id"),
                order_type="pos",
                discount_amount=Decimal(cart.get("discount_amount", "0")),
                coupon_code=cart.get("coupon_code"),
                same_state=data.same_state if data.same_state is not None else bool(cart.get("same_state", True)),
                items=items,
            )
            notes_prefix = data.notes or cart.get("notes") or "POS cart pending payment"

        from app.services.product_service import get_pos_sellable_stock

        for oi in order_payload.items:
            prod_row = (
                self.db.query(Product)
                .filter(Product.id == oi.product_id, Product.tenant_id == tenant_id)
                .first()
            )
            avail = (
                get_pos_sellable_stock(
                    self.db,
                    tenant_id=tenant_id,
                    store_id=data.store_id,
                    product=prod_row,
                    variant_id=getattr(oi, "variant_id", None),
                )
                if prod_row
                else Decimal("0")
            )
            if avail < Decimal(str(oi.quantity)):
                raise AppException(f"Insufficient stock for product ID {oi.product_id} in store #{data.store_id}")

        try:
            order = order_svc.create_order(
                tenant_id,
                user_id,
                order_payload,
                commit=False,
            )
            order.status = OrderStatus.PENDING.value
            order.payment_method = (data.payment_method or "upi").lower()
            order.payment_status = "pending"
            order.notes = notes_prefix

            payment = Payment(
                tenant_id=tenant_id,
                order_id=order.id,
                customer_id=order.customer_id,
                payment_method=order.payment_method,
                amount=order.total_amount,
                status=PaymentStatus.PENDING.value,
                transaction_id=None,
            )
            self.db.add(payment)
            self.db.commit()
            self.db.refresh(order)
            self.db.refresh(payment)

            from app.services.payment_service import PaymentService
            qr_info = PaymentService(self.db, tenant_id).generate_qr_payload(
                order.id,
                upi_id=data.upi_id,
                user=user,
            )

            if idem_cache_key:
                _PENDING_ORDER_IDEMPOTENCY[idem_cache_key] = order.id
                if redis_client:
                    try:
                        redis_client.setex(idem_cache_key, 3600, str(order.id))
                    except Exception:
                        pass

            cart_svc.set_pending_order(
                tenant_id,
                user_id,
                order.store_id,
                order.id,
                order.order_number,
                payment.id,
            )

            return PendingCartOrderResponse(
                order_id=order.id,
                order_number=order.order_number,
                store_id=order.store_id,
                customer_id=order.customer_id,
                status=order.status,
                payment_status=order.payment_status,
                payment_id=payment.id,
                payment_method=order.payment_method,
                subtotal=order.subtotal,
                discount_amount=order.discount_amount,
                tax_amount=order.tax_amount,
                total_amount=order.total_amount,
                upi_id=qr_info["upi_id"],
                payee_name=qr_info.get("payee_name") or "Retail Store",
                qr_payload=qr_info["qr_payload"],
                qr_code_base64=qr_info["qr_code_base64"],
                qr_url=f"/api/v1/payments/qr/{order.id}?mode=preview",
            )
        except Exception:
            self.db.rollback()
            raise

    def _prepare_pending_order_payload(
        self,
        tenant_id: int,
        user_id: int,
        data: PendingCartOrderRequest,
        cart_svc: CartService,
    ) -> tuple[OrderCreate, str]:
        if data.items:
            items = []
            for item in data.items:
                prod = (
                    self.db.query(Product)
                    .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                    .first()
                )
                if not prod:
                    raise NotFoundException(f"Product ID {item.product_id} not found")
                if hasattr(prod, "is_active") and not prod.is_active:
                    raise AppException(f"Product {prod.id} is inactive")
                unit_price = item.unit_price
                if unit_price is None:
                    unit_price = getattr(prod, "selling_price", None) or getattr(prod, "price", Decimal("0.00"))
                items.append(
                    OrderItemCreate(
                        product_id=item.product_id,
                        variant_id=getattr(item, "variant_id", None),
                        quantity=item.quantity,
                        unit_price=unit_price,
                        discount=item.discount or Decimal("0.00"),
                    )
                )
            order_payload = OrderCreate(
                store_id=data.store_id,
                customer_id=data.customer_id,
                order_type="pos",
                discount_amount=data.discount_amount or Decimal("0.00"),
                coupon_code=data.coupon_code,
                same_state=data.same_state,
                items=items,
            )
            notes_prefix = data.notes or "POS pending order"
        else:
            cart = cart_svc.get_cart(tenant_id, user_id, store_id=data.store_id)
            if not cart.get("items"):
                raise AppException("Cart is empty. Add items to cart or provide items in request.")
            if cart.get("store_id") != data.store_id:
                raise AppException("Cart store does not match request")

            stock_check = cart_svc.validate_stock(tenant_id, user_id, store_id=data.store_id)
            if not stock_check.get("is_valid"):
                bad = [i for i in stock_check.get("items", []) if not i.get("is_sufficient")]
                first_bad = bad[0] if bad else {}
                raise AppException(
                    f"Insufficient stock for product '{first_bad.get('product_name', 'Item')}' in selected store"
                )

            items = [
                OrderItemCreate(
                    product_id=item["product_id"],
                    variant_id=item.get("variant_id"),
                    quantity=int(Decimal(item["quantity"])),
                    unit_price=Decimal(item["unit_price"]),
                    discount=Decimal(item.get("discount", "0")),
                )
                for item in cart["items"]
            ]
            order_payload = OrderCreate(
                store_id=data.store_id,
                customer_id=data.customer_id or cart.get("customer_id"),
                order_type="pos",
                discount_amount=Decimal(cart.get("discount_amount", "0")),
                coupon_code=cart.get("coupon_code"),
                same_state=data.same_state if data.same_state is not None else bool(cart.get("same_state", True)),
                items=items,
            )
            notes_prefix = data.notes or cart.get("notes") or "POS cart pending payment"

        from app.services.product_service import get_pos_sellable_stock

        for oi in order_payload.items:
            prod_row = (
                self.db.query(Product)
                .filter(Product.id == oi.product_id, Product.tenant_id == tenant_id)
                .first()
            )
            avail = (
                get_pos_sellable_stock(
                    self.db,
                    tenant_id=tenant_id,
                    store_id=data.store_id,
                    product=prod_row,
                    variant_id=getattr(oi, "variant_id", None),
                )
                if prod_row
                else Decimal("0")
            )
            if avail < Decimal(str(oi.quantity)):
                raise AppException(f"Insufficient stock for product ID {oi.product_id} in store #{data.store_id}")

        return order_payload, notes_prefix

    def update_pending_order(
        self,
        tenant_id: int,
        user_id: int,
        order_id: int,
        data: PendingCartOrderRequest,
        user: Optional[User] = None,
    ) -> PendingCartOrderResponse:
        """Updates an existing unpaid pending POS order's items, discounts, and QR payload in place."""
        order = (
            self.db.query(Order)
            .filter(Order.id == order_id, Order.tenant_id == tenant_id)
            .first()
        )
        if not order:
            raise NotFoundException("Order not found")

        user = self._resolve_authorized_store(tenant_id, user_id, order.store_id, user=user)
        if data.store_id is not None and data.store_id != order.store_id:
            raise ForbiddenException("Access denied: cannot change store on pending order")
        data.store_id = order.store_id

        if order.status != OrderStatus.PENDING.value or order.payment_status == "paid":
            raise AppException(f"Only unpaid pending orders can be updated in place (current status: {order.status})")

        existing_inv = self.db.query(Invoice.id).filter(Invoice.order_id == order.id, Invoice.tenant_id == tenant_id).first()
        if existing_inv:
            raise AppException("Invoice already issued for this order")

        cart_svc = CartService(self.db)
        order_svc = OrderService(self.db)
        order_payload, notes_prefix = self._prepare_pending_order_payload(tenant_id, user_id, data, cart_svc)

        try:
            line_taxes: list[dict] = []
            new_items: list[OrderItem] = []
            for oi in order_payload.items:
                prod = self.db.query(Product).filter(Product.id == oi.product_id, Product.tenant_id == tenant_id).first()
                if not prod:
                    raise NotFoundException(f"Product ID {oi.product_id} not found")
                variant = None
                if oi.variant_id is not None:
                    variant = (
                        self.db.query(ProductVariant)
                        .filter(ProductVariant.id == oi.variant_id, ProductVariant.tenant_id == tenant_id)
                        .first()
                    )
                unit_price = oi.unit_price
                if unit_price is None:
                    unit_price = (
                        variant.selling_price
                        if (variant is not None and variant.selling_price is not None)
                        else (getattr(prod, "selling_price", None) or getattr(prod, "price", Decimal("0.00")))
                    )
                gst_rate = resolve_gst_rate(self.db, tenant_id, prod)
                tax = calculate_line_tax(
                    Decimal(str(oi.quantity)),
                    unit_price,
                    oi.discount or Decimal("0.00"),
                    gst_rate,
                    order_payload.same_state,
                )
                line_taxes.append(tax)
                new_items.append(
                    OrderItem(
                        order_id=order.id,
                        product_id=prod.id,
                        variant_id=oi.variant_id,
                        product_name=prod.name,
                        sku=(variant.sku if variant else prod.sku) or "",
                        quantity=int(oi.quantity),
                        unit_price=unit_price,
                        discount_amount=oi.discount or Decimal("0.00"),
                        tax_amount=tax["gst_amount"],
                        cgst_amount=tax["cgst_amount"],
                        sgst_amount=tax["sgst_amount"],
                        igst_amount=tax["igst_amount"],
                        total_amount=tax["total_amount"],
                    )
                )

            totals = aggregate_taxes(line_taxes)
            subtotal = totals["subtotal"]
            order_discount = Decimal("0.00")
            resolved_coupon = None
            if order_payload.coupon_code:
                coupon = order_svc._validate_coupon(tenant_id=tenant_id, coupon_code=order_payload.coupon_code, order_amount=subtotal)
                order_discount = order_svc._calculate_coupon_discount(coupon, subtotal)
                resolved_coupon = coupon.code
            elif order_payload.discount_amount:
                order_discount = order_svc._calculate_order_discount(subtotal, order_payload.discount_amount)

            grand_total = max(Decimal("0.00"), (totals["grand_total"] - order_discount).quantize(Decimal("0.01")))

            self.db.query(OrderItem).filter(OrderItem.order_id == order.id).delete()
            for ni in new_items:
                self.db.add(ni)

            order.customer_id = order_payload.customer_id
            order.coupon_code = resolved_coupon
            order.subtotal = subtotal
            order.discount_amount = order_discount
            order.tax_amount = totals["gst_amount"]
            order.cgst_amount = totals["cgst_amount"]
            order.sgst_amount = totals["sgst_amount"]
            order.igst_amount = totals["igst_amount"]
            order.total_amount = grand_total
            order.payment_method = (data.payment_method or order.payment_method or "upi").lower()
            order.notes = notes_prefix

            payment = (
                self.db.query(Payment)
                .filter(Payment.order_id == order.id, Payment.tenant_id == tenant_id, Payment.status == PaymentStatus.PENDING.value)
                .order_by(Payment.id.desc())
                .first()
            )
            if payment is None:
                payment = Payment(
                    tenant_id=tenant_id,
                    order_id=order.id,
                    customer_id=order.customer_id,
                    payment_method=order.payment_method,
                    amount=order.total_amount,
                    status=PaymentStatus.PENDING.value,
                )
                self.db.add(payment)
            else:
                payment.customer_id = order.customer_id
                payment.payment_method = order.payment_method
                payment.amount = order.total_amount

            self.db.commit()
            self.db.refresh(order)
            self.db.refresh(payment)

            from app.services.payment_service import PaymentService
            qr_info = PaymentService(self.db, tenant_id).generate_qr_payload(
                order.id,
                upi_id=data.upi_id,
                user=user,
            )
            cart_svc.set_pending_order(
                tenant_id,
                user_id,
                order.store_id,
                order.id,
                order.order_number,
                payment.id,
            )
            return PendingCartOrderResponse(
                order_id=order.id,
                order_number=order.order_number,
                store_id=order.store_id,
                customer_id=order.customer_id,
                status=order.status,
                payment_status=order.payment_status,
                payment_id=payment.id,
                payment_method=order.payment_method,
                subtotal=order.subtotal,
                discount_amount=order.discount_amount,
                tax_amount=order.tax_amount,
                total_amount=order.total_amount,
                upi_id=qr_info["upi_id"],
                payee_name=qr_info.get("payee_name") or "Retail Store",
                qr_payload=qr_info["qr_payload"],
                qr_code_base64=qr_info["qr_code_base64"],
                qr_url=f"/api/v1/payments/qr/{order.id}?mode=preview",
            )
        except Exception:
            self.db.rollback()
            raise

    def get_pending_order_status(
        self,
        tenant_id: int,
        user_id: int,
        order_id: int,
        force_check: bool = False,
        user: Optional[User] = None,
    ) -> PendingOrderStatusResponse:
        order = (
            self.db.query(Order)
            .filter(Order.id == order_id, Order.tenant_id == tenant_id)
            .first()
        )
        if not order:
            raise NotFoundException("Order not found")

        self._resolve_authorized_store(tenant_id, user_id, order.store_id, user=user)

        payment_rec = (
            self.db.query(Payment)
            .filter(Payment.order_id == order.id, Payment.tenant_id == tenant_id)
            .order_by(Payment.id.desc())
            .first()
        )
        invoice = (
            self.db.query(Invoice)
            .filter(Invoice.order_id == order.id, Invoice.tenant_id == tenant_id)
            .first()
        )
        verified_webhook = self._find_verified_webhook(tenant_id, order, payment_rec)

        gateway_name = None
        if verified_webhook and verified_webhook.gateway_name:
            gateway_name = verified_webhook.gateway_name
        elif payment_rec and getattr(payment_rec, "gateway_id", None):
            from app.models.payment import PaymentGateway
            gw = self.db.query(PaymentGateway).filter(PaymentGateway.id == payment_rec.gateway_id).first()
            gateway_name = gw.gateway_name if gw else None

        if force_check and verified_webhook and payment_rec and payment_rec.status == PaymentStatus.PENDING.value:
            payment_rec.status = PaymentStatus.COMPLETED.value
            payment_rec.paid_at = payment_rec.paid_at or datetime.utcnow()
            if verified_webhook.transaction_id and not payment_rec.transaction_id:
                payment_rec.transaction_id = verified_webhook.transaction_id
            payment_rec.gateway_response = f"Verified via webhook ({verified_webhook.event_type})"
            self.db.commit()
            self.db.refresh(payment_rec)

        pmt_status = (payment_rec.status if payment_rec else order.payment_status or "pending").lower()
        ord_status = (order.status or "pending").lower()
        if ord_status == OrderStatus.CANCELLED.value or pmt_status == PaymentStatus.FAILED.value:
            poll_status = "failed"
        elif invoice is not None or (order.payment_status or "").lower() == "paid" or pmt_status in ("completed", "paid", "success"):
            poll_status = "paid"
        else:
            poll_status = "pending"

        tx_ref = (
            (verified_webhook.transaction_id if verified_webhook else None)
            or (payment_rec.gateway_transaction_id if payment_rec else None)
            or (payment_rec.transaction_id if payment_rec else None)
        )
        amount_paid = (
            payment_rec.amount
            if (payment_rec and poll_status == "paid")
            else Decimal("0.00")
        )
        return PendingOrderStatusResponse(
            order_id=order.id,
            order_number=order.order_number,
            payment_id=payment_rec.id if payment_rec else None,
            status=poll_status,
            payment_status=pmt_status,
            order_status=ord_status,
            amount_paid=amount_paid,
            utr=tx_ref,
            transaction_reference=tx_ref,
            gateway_name=gateway_name,
            verified_at=(payment_rec.paid_at if payment_rec else None),
            verified_by_webhook=verified_webhook is not None,
            invoice_id=invoice.id if invoice else None,
        )

    def complete_pending_order(
        self,
        tenant_id: int,
        user_id: int,
        order_id: int,
        data: PendingOrderCompleteRequest,
        user: Optional[User] = None,
    ) -> Invoice:
        """Verify payment on a pending POS order, confirm order & deduct stock, generate invoice cleanly without duplicate sales."""
        order = (
            self.db.query(Order)
            .filter(Order.id == order_id, Order.tenant_id == tenant_id)
            .first()
        )
        if not order:
            raise NotFoundException("Order not found")

        self._resolve_authorized_store(tenant_id, user_id, order.store_id, user=user)

        if order.status == OrderStatus.CANCELLED.value:
            raise AppException("Cancelled order cannot be completed. Create a new pending order.")

        existing_invoice = (
            self.db.query(Invoice)
            .options(
                selectinload(Invoice.items).joinedload(InvoiceItem.product),
                selectinload(Invoice.items).joinedload(InvoiceItem.variant_rel),
                selectinload(Invoice.payments),
            )
            .filter(Invoice.order_id == order.id, Invoice.tenant_id == tenant_id)
            .first()
        )
        if existing_invoice and order.payment_status == "paid":
            return existing_invoice

        tx_ref = (data.transaction_reference or "").strip() or None
        if tx_ref:
            dup = (
                self.db.query(Payment)
                .filter(
                    Payment.tenant_id == tenant_id,
                    Payment.transaction_id == tx_ref,
                    Payment.order_id != order.id,
                    Payment.status.in_(["completed", "success"]),
                )
                .first()
            )
            if dup:
                raise AppException("Transaction reference is already linked to another completed payment")

        try:
            order_svc = OrderService(self.db)
            payment_query = self.db.query(Payment).filter(
                Payment.tenant_id == tenant_id,
                Payment.order_id == order.id,
            )
            if data.payment_id:
                payment_rec = payment_query.filter(Payment.id == data.payment_id).first()
                if not payment_rec:
                    raise NotFoundException("Pending payment not found for this order")
            else:
                payment_rec = payment_query.order_by(Payment.id.desc()).first()

            if payment_rec is None:
                payment_rec = Payment(
                    tenant_id=tenant_id,
                    order_id=order.id,
                    customer_id=order.customer_id,
                    payment_method=(data.payment_method or order.payment_method or "upi").lower(),
                    amount=order.total_amount,
                    status=PaymentStatus.PENDING.value,
                )
                self.db.add(payment_rec)
                self.db.flush()

            verified_webhook = self._find_verified_webhook(tenant_id, order, payment_rec, tx_ref=tx_ref)
            target_method = (data.payment_method or payment_rec.payment_method or "upi").lower()
            self._validate_non_cash_completion_proof(
                tenant_id=tenant_id,
                order=order,
                payment_rec=payment_rec,
                payment_method=target_method,
                tx_ref=tx_ref,
                verified_webhook=verified_webhook,
            )

            benefits = self._resolve_checkout_benefits(
                tenant_id=tenant_id,
                store_id=order.store_id,
                customer_id=order.customer_id,
                gross_payable=order.total_amount,
                loyalty_points_requested=getattr(data, "loyalty_points_redeemed", None),
                credit_note_no=getattr(data, "credit_note_no", None),
                credit_note_amount=getattr(data, "credit_note_amount", None),
                user=user,
            )

            if data.payments:
                split_sum = sum((p.amount for p in data.payments), Decimal("0"))
                if split_sum != benefits["net_payable"]:
                    raise AppException(
                        f"Split payment total ({split_sum}) must match net payable ({benefits['net_payable']})"
                    )
                payment_rec.payment_method = data.payments[0].payment_mode.lower()
                payment_rec.amount = data.payments[0].amount
                payment_rec.amount_tendered = data.payments[0].amount_tendered
                payment_rec.change_due = data.payments[0].change_due
                if data.payments[0].transaction_reference:
                    payment_rec.transaction_id = data.payments[0].transaction_reference
            else:
                payment_rec.payment_method = target_method
                payment_rec.amount = benefits["net_payable"]

            payment_rec.status = PaymentStatus.COMPLETED.value
            payment_rec.paid_at = payment_rec.paid_at or datetime.utcnow()
            payment_rec.gateway_response = (
                data.gateway_response
                or (f"Verified via webhook ({verified_webhook.event_type})" if verified_webhook else "Verified via UTR/reference")
            )
            if data.shift_id is not None:
                payment_rec.shift_id = data.shift_id
            if data.amount_tendered is not None:
                payment_rec.amount_tendered = data.amount_tendered
            if tx_ref:
                payment_rec.transaction_id = tx_ref
            elif verified_webhook and verified_webhook.transaction_id and not payment_rec.transaction_id:
                payment_rec.transaction_id = verified_webhook.transaction_id

            order.payment_status = "paid"
            order.payment_method = (
                "split"
                if (data.payments and len(data.payments) > 1)
                else payment_rec.payment_method
            )

            if order.status == OrderStatus.PENDING.value:
                order.status = OrderStatus.DRAFT.value

            if order.status not in (OrderStatus.CONFIRMED.value, OrderStatus.DELIVERED.value):
                order = order_svc.confirm_order(tenant_id, order.id, commit=False)

            invoice = self.create_invoice(
                tenant_id,
                order.id,
                same_state=data.same_state,
                commit=False,
            )
            invoice.status = "paid"
            payment_rec.invoice_id = invoice.id
            verified_payments: list[Payment] = [payment_rec]
            if data.payments and len(data.payments) > 1:
                for extra_p in data.payments[1:]:
                    extra_rec = Payment(
                        tenant_id=tenant_id,
                        order_id=order.id,
                        invoice_id=invoice.id,
                        shift_id=data.shift_id,
                        customer_id=order.customer_id,
                        payment_method=extra_p.payment_mode,
                        amount=extra_p.amount,
                        amount_tendered=extra_p.amount_tendered,
                        change_due=extra_p.change_due,
                        transaction_id=extra_p.transaction_reference,
                        status=PaymentStatus.COMPLETED.value,
                        paid_at=datetime.utcnow(),
                    )
                    self.db.add(extra_rec)
                    verified_payments.append(extra_rec)

            self._deduct_wallet_for_payments(
                tenant_id=tenant_id,
                store_id=order.store_id,
                customer_id=order.customer_id,
                invoice=invoice,
                order=order,
                payment_records=verified_payments,
                user=user,
            )

            redeemed_pts, earned_pts, cn_applied = self._apply_atomic_checkout_benefits(
                tenant_id=tenant_id,
                store_id=order.store_id,
                customer_id=order.customer_id,
                invoice=invoice,
                order_id=order.id,
                benefits=benefits,
                user=user,
            )
            self.db.flush()

            AuditService(self.db).log(
                tenant_id,
                user_id,
                "pending_order_completed",
                "invoice",
                invoice.id,
                {
                    "order_id": order.id,
                    "invoice_number": invoice.invoice_number,
                    "payment_id": payment_rec.id,
                    "payment_method": payment_rec.payment_method,
                    "transaction_id": payment_rec.transaction_id,
                },
            )

            cart_svc = CartService(self.db)
            current_cart = cart_svc._load_cart(tenant_id, user_id, store_id=order.store_id)
            if current_cart.get("store_id") in (None, order.store_id) and current_cart.get("items"):
                cart_svc.clear_cart(tenant_id, user_id, cancel_pending=False, store_id=order.store_id)
            else:
                cart_svc.clear_pending_order(tenant_id, user_id, order_id=order.id, store_id=order.store_id)

            self.db.commit()
            self._queue_automatic_invoice_sms(invoice)
            result_inv = (
                self.db.query(Invoice)
                .options(
                    selectinload(Invoice.items).joinedload(InvoiceItem.product),
                    selectinload(Invoice.items).joinedload(InvoiceItem.variant_rel),
                    selectinload(Invoice.payments),
                )
                .filter(Invoice.id == invoice.id)
                .first()
                or invoice
            )
            result_inv.loyalty_points_redeemed = redeemed_pts
            result_inv.loyalty_points_earned = earned_pts
            result_inv.credit_note_applied_amount = cn_applied
            return result_inv
        except Exception:
            self.db.rollback()
            raise

    def fail_pending_order(
        self,
        tenant_id: int,
        user_id: int,
        order_id: int,
        data: PendingOrderFailRequest,
        user: Optional[User] = None,
    ) -> PendingOrderFailResponse:
        """Mark pending order payment as failed/cancelled without deducting stock or creating duplicate sales."""
        order = (
            self.db.query(Order)
            .filter(Order.id == order_id, Order.tenant_id == tenant_id)
            .first()
        )
        if not order:
            raise NotFoundException("Order not found")

        self._resolve_authorized_store(tenant_id, user_id, order.store_id, user=user)

        existing_invoice = (
            self.db.query(Invoice)
            .filter(Invoice.order_id == order.id, Invoice.tenant_id == tenant_id)
            .first()
        )
        if existing_invoice or order.payment_status == "paid":
            raise AppException("Order has already been paid/invoiced and cannot be marked failed")

        payments = (
            self.db.query(Payment)
            .filter(Payment.tenant_id == tenant_id, Payment.order_id == order.id)
            .all()
        )
        for pmt in payments:
            if data.payment_id and pmt.id != data.payment_id:
                continue
            if pmt.status == PaymentStatus.PENDING.value:
                pmt.status = PaymentStatus.FAILED.value
                pmt.gateway_response = data.reason or "Payment failed"

        order.status = OrderStatus.CANCELLED.value
        order.payment_status = "failed"
        reason_text = (data.reason or "Payment cancelled or failed").strip()
        order.notes = f"{order.notes} | Failed: {reason_text}".strip(" |")

        self.db.commit()
        CartService(self.db).clear_pending_order(tenant_id, user_id, order_id=order.id, store_id=order.store_id)
        return PendingOrderFailResponse(
            success=True,
            order_id=order.id,
            order_status=order.status,
            payment_status=order.payment_status,
            message="Pending order cancelled and payment marked as failed",
        )

    def get_invoice(
        self,
        tenant_id: int,
        invoice_id: int,
        user: Optional[User] = None,
        system_context: bool = False,
    ) -> Invoice:
        invoice = (
            self.db.query(Invoice)
            .options(
                selectinload(Invoice.items).joinedload(InvoiceItem.product),
                selectinload(Invoice.items).joinedload(InvoiceItem.variant_rel),
                selectinload(Invoice.payments),
            )
            .filter(
                Invoice.id == invoice_id,
                Invoice.tenant_id == tenant_id,
            )
            .first()
        )

        if not invoice:
            raise NotFoundException("Invoice not found")

        if not invoice.pdf_url:
            invoice.pdf_url = f"/api/v1/invoices/{invoice.id}/pdf"

        if not system_context:
            if user is None:
                raise ForbiddenException("Access denied: user context required")
            enforce_single_store_access(
                self.db,
                user,
                invoice.store_id,
                cross_store_msg="Access denied: invoice belongs to another store",
                not_found_msg="Invoice not found",
            )

        return invoice

    def _build_invoice_list_query(
        self,
        tenant_id: int,
        invoice_number: str | None = None,
        customer_name: str | None = None,
        mobile: str | None = None,
        gstin: str | None = None,
        payment_status: str | None = None,
        date_from=None,
        date_to=None,
        store_id: int | None = None,
        search: str | None = None,
        status: str | None = None,
        customer_id: int | None = None,
        order_id: int | None = None,
        is_b2b: bool | None = None,
        order_type: str | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
        user: Optional[User] = None,
        system_context: bool = False,
    ):
        from app.utils.pagination import escape_like, normalize_date_bounds

        query = self.db.query(Invoice).filter(Invoice.tenant_id == tenant_id)

        effective_store_id = store_id
        if not system_context:
            if user is None:
                raise ForbiddenException("Access denied: user context required")
            effective_store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: store staff cannot query other stores' invoices",
                not_found_msg=f"Store {store_id} not found" if store_id is not None else "Store not found",
            )

        if effective_store_id is not None:
            query = query.filter(Invoice.store_id == effective_store_id)

        if order_id is not None:
            query = query.filter(Invoice.order_id == order_id)

        if is_b2b is not None:
            query = query.filter(Invoice.is_b2b.is_(is_b2b))

        if min_amount is not None:
            query = query.filter(Invoice.total_amount >= min_amount)

        if max_amount is not None:
            query = query.filter(Invoice.total_amount <= max_amount)

        if invoice_number:
            inv_pat = f"%{escape_like(invoice_number.strip())}%"
            query = query.filter(
                Invoice.invoice_number.ilike(inv_pat, escape="\\")
            )

        if status:
            st_lower = status.strip().lower()
            if st_lower in ("cancelled", "void"):
                query = query.filter(func.lower(Invoice.status).in_(["cancelled", "void"]))
            else:
                query = query.filter(func.lower(Invoice.status) == st_lower)

        start_dt, end_dt = normalize_date_bounds(date_from, date_to)
        if start_dt is not None:
            query = query.filter(Invoice.created_at >= start_dt)

        if end_dt is not None:
            query = query.filter(Invoice.created_at <= end_dt)

        needs_customer = bool(search or customer_name or mobile or gstin)
        needs_order = bool(needs_customer or customer_id is not None or payment_status or order_type)

        if needs_order:
            query = query.outerjoin(Order, Invoice.order_id == Order.id)

        if order_type:
            query = query.filter(
                func.lower(func.trim(func.coalesce(Order.order_type, ""))) == order_type.strip().lower()
            )

        if customer_id is not None:
            query = query.filter(Order.customer_id == customer_id)

        if needs_customer:
            query = query.outerjoin(Customer, Order.customer_id == Customer.id)

            if search:
                pattern = f"%{escape_like(search.strip())}%"
                query = query.filter(
                    or_(
                        Invoice.invoice_number.ilike(pattern, escape="\\"),
                        Order.order_number.ilike(pattern, escape="\\"),
                        Customer.name.ilike(pattern, escape="\\"),
                        Customer.phone.ilike(pattern, escape="\\"),
                        Customer.gstin.ilike(pattern, escape="\\"),
                    )
                )

            if customer_name:
                query = query.filter(Customer.name.ilike(f"%{escape_like(customer_name.strip())}%", escape="\\"))

            if mobile:
                query = query.filter(Customer.phone.ilike(f"%{escape_like(mobile.strip())}%", escape="\\"))

            if gstin:
                query = query.filter(Customer.gstin.ilike(f"%{escape_like(gstin.strip())}%", escape="\\"))

        if payment_status:
            ps_lower = payment_status.strip().lower()
            query = query.outerjoin(Payment, Payment.order_id == Order.id)

            if ps_lower in ["paid", "completed", "success"]:
                query = query.filter(
                    or_(
                        func.lower(Invoice.status) == "paid",
                        and_(
                            Payment.status.in_(["completed", "success", "paid"]),
                            ~func.lower(Invoice.status).in_(
                                ["partial", "unpaid", "pending", "cancelled", "void", "refunded", "partially_refunded"]
                            ),
                        ),
                    )
                )
            elif ps_lower == "unpaid":
                query = query.filter(
                    or_(
                        func.lower(Payment.status) == "unpaid",
                        func.lower(Invoice.status) == "unpaid",
                        and_(
                            func.lower(Invoice.status) == "issued",
                            or_(
                                Order.payment_status.is_(None),
                                func.lower(Order.payment_status).in_(["unpaid", "pending"]),
                            ),
                        ),
                    )
                )
            elif ps_lower == "cancelled":
                query = query.filter(
                    or_(
                        Payment.status == "cancelled",
                        func.lower(Invoice.status).in_(["cancelled", "void"]),
                    )
                )
            else:
                query = query.filter(
                    or_(
                        func.lower(Payment.status) == ps_lower,
                        func.lower(Invoice.status) == ps_lower,
                    )
                )

        return query, effective_store_id

    def list_invoices(
        self,
        tenant_id: int,
        invoice_number: str | None = None,
        customer_name: str | None = None,
        mobile: str | None = None,
        gstin: str | None = None,
        payment_status: str | None = None,
        date_from=None,
        date_to=None,
        store_id: int | None = None,
        search: str | None = None,
        status: str | None = None,
        customer_id: int | None = None,
        order_id: int | None = None,
        is_b2b: bool | None = None,
        order_type: str | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        user: Optional[User] = None,
        system_context: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> list[Invoice]:
        base_query, _ = self._build_invoice_list_query(
            tenant_id=tenant_id,
            invoice_number=invoice_number,
            customer_name=customer_name,
            mobile=mobile,
            gstin=gstin,
            payment_status=payment_status,
            date_from=date_from,
            date_to=date_to,
            store_id=store_id,
            search=search,
            status=status,
            customer_id=customer_id,
            order_id=order_id,
            is_b2b=is_b2b,
            order_type=order_type,
            min_amount=min_amount,
            max_amount=max_amount,
            user=user,
            system_context=system_context,
        )
        sort_col = {
            "total_amount": Invoice.total_amount,
            "invoice_number": Invoice.invoice_number,
        }.get((sort_by or "created_at").lower(), Invoice.created_at)
        order_expr = sort_col.asc() if (sort_order or "desc").lower() == "asc" else sort_col.desc()
        id_tie = Invoice.id.asc() if (sort_order or "desc").lower() == "asc" else Invoice.id.desc()
        offset = max(0, (page - 1) * page_size)
        return (
            base_query.options(
                selectinload(Invoice.items).joinedload(InvoiceItem.product),
                selectinload(Invoice.items).joinedload(InvoiceItem.variant_rel),
                selectinload(Invoice.payments),
            )
            .distinct()
            .order_by(order_expr, id_tie)
            .offset(offset)
            .limit(page_size)
            .all()
        )

    def _get_invoice_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> dict[str, int]:
        from sqlalchemy import case
        q = self.db.query(
            func.count(Invoice.id).label("total"),
            func.count(case((func.lower(Invoice.status) == "paid", 1))).label("paid"),
            func.count(case((func.lower(Invoice.status).in_(["unpaid", "pending", "issued"]), 1))).label("unpaid"),
            func.count(case((func.lower(Invoice.status) == "partial", 1))).label("partial"),
            func.count(case((func.lower(Invoice.status).in_(["cancelled", "void"]), 1))).label("cancelled"),
            func.count(case((func.lower(Invoice.status).in_(["refunded", "partially_refunded"]), 1))).label("refunded"),
        ).filter(Invoice.tenant_id == tenant_id)
        if store_id is not None:
            q = q.filter(Invoice.store_id == store_id)
        row = q.one()
        return {
            "total": int(row.total or 0),
            "paid": int(row.paid or 0),
            "unpaid": int(row.unpaid or 0),
            "partial": int(row.partial or 0),
            "cancelled": int(row.cancelled or 0),
            "refunded": int(row.refunded or 0),
        }

    def list_invoices_with_counts(
        self,
        tenant_id: int,
        invoice_number: str | None = None,
        customer_name: str | None = None,
        mobile: str | None = None,
        gstin: str | None = None,
        payment_status: str | None = None,
        date_from=None,
        date_to=None,
        store_id: int | None = None,
        search: str | None = None,
        status: str | None = None,
        customer_id: int | None = None,
        order_id: int | None = None,
        is_b2b: bool | None = None,
        order_type: str | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        user: Optional[User] = None,
        system_context: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        from app.utils.pagination import compute_total_pages
        base_query, effective_store_id = self._build_invoice_list_query(
            tenant_id=tenant_id,
            invoice_number=invoice_number,
            customer_name=customer_name,
            mobile=mobile,
            gstin=gstin,
            payment_status=payment_status,
            date_from=date_from,
            date_to=date_to,
            store_id=store_id,
            search=search,
            status=status,
            customer_id=customer_id,
            order_id=order_id,
            is_b2b=is_b2b,
            order_type=order_type,
            min_amount=min_amount,
            max_amount=max_amount,
            user=user,
            system_context=system_context,
        )
        total = int(base_query.with_entities(func.count(func.distinct(Invoice.id))).scalar() or 0)
        sort_col = {
            "total_amount": Invoice.total_amount,
            "invoice_number": Invoice.invoice_number,
        }.get((sort_by or "created_at").lower(), Invoice.created_at)
        order_expr = sort_col.asc() if (sort_order or "desc").lower() == "asc" else sort_col.desc()
        id_tie = Invoice.id.asc() if (sort_order or "desc").lower() == "asc" else Invoice.id.desc()
        offset = max(0, (page - 1) * page_size)
        items = (
            base_query.options(
                selectinload(Invoice.items).joinedload(InvoiceItem.product),
                selectinload(Invoice.items).joinedload(InvoiceItem.variant_rel),
                selectinload(Invoice.payments),
            )
            .distinct()
            .order_by(order_expr, id_tie)
            .offset(offset)
            .limit(page_size)
            .all()
        )
        counts = self._get_invoice_counts(tenant_id, store_id=effective_store_id)
        return {
            "success": True,
            "message": "Invoices retrieved successfully" if items else "No invoices found",
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
            "counts": counts,
        }

    def list_pending_orders(
        self,
        tenant_id: int,
        store_id: int | None = None,
        search: str | None = None,
        date_from=None,
        date_to=None,
        page: int = 1,
        page_size: int = 20,
        user: Optional[User] = None,
    ) -> dict:
        """List unpaid/pending POS orders awaiting UPI or card completion."""
        from app.utils.pagination import compute_total_pages, escape_like, normalize_date_bounds

        effective_store_id = resolve_effective_store_id(
            self.db,
            user,
            store_id,
            missing_store_msg="Access denied: user has no assigned store",
            cross_store_msg="Access denied: cannot view pending orders for another store",
        )
        q = (
            self.db.query(Order)
            .outerjoin(Customer, Order.customer_id == Customer.id)
            .filter(
                Order.tenant_id == tenant_id,
                func.lower(Order.status) == "pending",
                func.lower(func.coalesce(Order.order_type, "pos")) == "pos",
            )
        )
        if effective_store_id is not None:
            q = q.filter(Order.store_id == effective_store_id)

        start_dt, end_dt = normalize_date_bounds(date_from, date_to)
        if start_dt is not None:
            q = q.filter(Order.created_at >= start_dt)
        if end_dt is not None:
            q = q.filter(Order.created_at <= end_dt)

        if search and search.strip():
            pat = f"%{escape_like(search.strip())}%"
            q = q.filter(
                or_(
                    Order.order_number.ilike(pat, escape="\\"),
                    Customer.name.ilike(pat, escape="\\"),
                    Customer.phone.ilike(pat, escape="\\"),
                )
            )

        total = int(q.count())
        offset = max(0, (page - 1) * page_size)
        orders = (
            q.options(selectinload(Order.items), joinedload(Order.customer))
            .order_by(Order.created_at.desc(), Order.id.desc())
            .offset(offset)
            .limit(page_size)
            .all()
        )
        items = [
            {
                "order_id": o.id,
                "order_number": o.order_number,
                "store_id": o.store_id,
                "customer_id": o.customer_id,
                "customer_name": o.customer.name if o.customer else None,
                "customer_phone": o.customer.phone if o.customer else None,
                "status": o.status,
                "payment_status": o.payment_status,
                "payment_method": o.payment_method,
                "items_count": len(o.items or []),
                "total_amount": o.total_amount,
                "created_at": o.created_at,
            }
            for o in orders
        ]
        return {
            "success": True,
            "message": "Pending POS orders retrieved successfully" if items else "No pending POS orders found",
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
        }

    def pay_invoice(
        self,
        tenant_id: int,
        user_id: int,
        invoice_id: int,
        payload,
        user: Optional[User] = None,
    ) -> Invoice:
        """Record one or more completed payments against an unpaid/partial invoice."""
        from app.core.exceptions import ConflictException

        self.get_invoice(tenant_id, invoice_id, user=user)
        order, invoice = self._lock_order_then_invoice(tenant_id, invoice_id)

        inv_st = (invoice.status or "").strip().lower()
        if inv_st in {"void", "cancelled", "refunded"}:
            raise ConflictException(f"Cannot collect payment for {inv_st} invoice")
        if inv_st == "paid":
            raise ConflictException("Invoice is already fully paid")

        from app.models.credit_note_redemption import CreditNoteRedemption

        existing_payments = sum(
            (
                Decimal(str(p.amount or 0))
                for p in self.db.query(Payment)
                .filter(
                    Payment.tenant_id == tenant_id,
                    or_(
                        Payment.invoice_id == invoice.id,
                        Payment.order_id == invoice.order_id,
                    ),
                    Payment.status.in_(["completed", "success", "paid"]),
                )
                .all()
            ),
            Decimal("0.00"),
        )
        redemp_filter = (
            or_(
                CreditNoteRedemption.invoice_id == invoice.id,
                CreditNoteRedemption.order_id == invoice.order_id,
            )
            if invoice.order_id is not None
            else (CreditNoteRedemption.invoice_id == invoice.id)
        )
        existing_cn_redeemed = Decimal(
            str(
                self.db.query(func.coalesce(func.sum(CreditNoteRedemption.amount_redeemed), Decimal("0.00")))
                .filter(CreditNoteRedemption.tenant_id == tenant_id, redemp_filter)
                .scalar()
                or "0.00"
            )
        )
        existing_paid = existing_payments + existing_cn_redeemed
        remaining = max(Decimal("0.00"), Decimal(str(invoice.total_amount or 0)) - existing_paid)
        if remaining <= Decimal("0.00"):
            invoice.status = "paid"
            if order:
                order.payment_status = "paid"
            self.db.commit()
            return self.get_invoice(tenant_id, invoice.id, user=user)

        collect_total = sum((Decimal(str(p.amount)) for p in payload.payments), Decimal("0.00"))
        if collect_total > remaining + Decimal("0.01"):
            raise AppException(
                f"Collected amount ({collect_total:.2f}) exceeds remaining balance ({remaining:.2f})"
            )

        effective_shift_id = self._resolve_pos_shift_id(
            tenant_id=tenant_id,
            store_id=invoice.store_id or (order.store_id if order else None),
            requested_shift_id=payload.shift_id,
            user=user,
        )

        customer_id = (order.customer_id if order else None) or getattr(invoice, "customer_id", None)
        collected_payments: list[Payment] = []
        for ps in payload.payments:
            pm_val = str(ps.payment_mode).strip().lower()
            amt_dec = Decimal(str(ps.amount)).quantize(Decimal("0.01"))
            amount_tendered, change_due = self._resolve_cash_tender_fields(
                pm_val,
                amt_dec,
                ps.amount_tendered,
                ps.change_due,
            )
            tx_ref = ps.transaction_reference
            if tx_ref:
                dup = (
                    self.db.query(Payment)
                    .filter(
                        Payment.tenant_id == tenant_id,
                        Payment.transaction_id == tx_ref,
                        Payment.status.in_(["completed", "success", "paid"]),
                    )
                    .first()
                )
                if dup:
                    raise AppException("Transaction reference is already linked to another payment")

            pmt = Payment(
                tenant_id=tenant_id,
                order_id=invoice.order_id,
                invoice_id=invoice.id,
                customer_id=customer_id,
                payment_method=pm_val,
                amount=amt_dec,
                amount_tendered=amount_tendered,
                change_due=change_due,
                transaction_id=tx_ref,
                gateway_response=payload.notes or "Collected against invoice",
                status=PaymentStatus.COMPLETED.value,
                paid_at=datetime.utcnow(),
                shift_id=effective_shift_id,
            )
            self.db.add(pmt)
            collected_payments.append(pmt)

        self._deduct_wallet_for_payments(
            tenant_id=tenant_id,
            store_id=invoice.store_id or (order.store_id if order else None),
            customer_id=customer_id,
            invoice=invoice,
            order=order,
            payment_records=collected_payments,
            user=user,
        )

        new_paid_total = existing_paid + collect_total
        is_fully_paid = new_paid_total + Decimal("0.01") >= Decimal(str(invoice.total_amount or 0))
        invoice.status = "paid" if is_fully_paid else "partial"
        if order:
            order.payment_status = "paid" if is_fully_paid else "partial"
            order.payment_method = str(payload.payments[0].payment_mode).strip().lower()

        self.db.flush()
        AuditService(self.db).log(
            tenant_id,
            user_id,
            "invoice_payment_collected",
            "invoice",
            invoice.id,
            {
                "invoice_number": invoice.invoice_number,
                "collected_amount": str(collect_total),
                "new_status": invoice.status,
            },
        )
        self.db.commit()
        return self.get_invoice(tenant_id, invoice.id, user=user)

    def export_invoices(
        self,
        tenant_id: int,
        format: str = "excel",
        store_id: int | None = None,
        status: str | None = None,
        payment_status: str | None = None,
        customer_id: int | None = None,
        order_id: int | None = None,
        is_b2b: bool | None = None,
        order_type: str | None = None,
        invoice_number: str | None = None,
        customer_name: str | None = None,
        mobile: str | None = None,
        gstin: str | None = None,
        search: str | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
        date_from=None,
        date_to=None,
        user: Optional[User] = None,
    ):
        """Export filtered invoices / GST register to Excel or CSV."""
        from app.core.export_utils import build_csv_bytes
        from app.services.document_settings_service import DocumentSettingsService
        from app.services.excel_export_service import ExcelExportService

        f_clean = (format or "excel").strip().lower()
        if f_clean not in {"excel", "csv", "pdf"}:
            raise AppException(f"Unsupported export format: '{format}'", status_code=422)

        base_query, effective_store_id = self._build_invoice_list_query(
            tenant_id=tenant_id,
            invoice_number=invoice_number,
            customer_name=customer_name,
            mobile=mobile,
            gstin=gstin,
            payment_status=payment_status,
            date_from=date_from,
            date_to=date_to,
            store_id=store_id,
            search=search,
            status=status,
            customer_id=customer_id,
            order_id=order_id,
            is_b2b=is_b2b,
            order_type=order_type,
            min_amount=min_amount,
            max_amount=max_amount,
            user=user,
        )
        invoices = (
            base_query.options(
                joinedload(Invoice.order).joinedload(Order.customer),
                selectinload(Invoice.payments),
            )
            .distinct()
            .order_by(Invoice.created_at.desc(), Invoice.id.desc())
            .limit(10000)
            .all()
        )
        store_ids = {inv.store_id for inv in invoices if inv.store_id is not None}
        store_names: dict[int, str] = {}
        if store_ids:
            store_rows = (
                self.db.query(Store.id, Store.name)
                .filter(Store.tenant_id == tenant_id, Store.id.in_(store_ids))
                .all()
            )
            store_names = {sid: sname for sid, sname in store_rows if sname}

        headers = [
            "Invoice ID",
            "Invoice Number",
            "Store Name",
            "Order Number",
            "B2B",
            "Customer Name",
            "Customer Phone",
            "Customer GSTIN",
            "Status",
            "Taxable Subtotal",
            "Discount Amount",
            "CGST",
            "SGST",
            "IGST",
            "Total Amount",
            "Paid Amount",
            "Balance Due",
            "Payment Mode(s)",
            "Created At",
        ]
        rows = []
        for inv in invoices:
            ord_obj = inv.order
            cust_obj = ord_obj.customer if ord_obj else None
            pmts = [
                p
                for p in (inv.payments or [])
                if str(getattr(p, "status", "") or "").lower() in ("completed", "paid", "captured", "success")
            ]
            paid_amt = sum((Decimal(str(p.amount or 0)) for p in pmts), Decimal("0.00"))
            total_amt = Decimal(str(inv.total_amount or 0))
            balance_due = max(Decimal("0.00"), total_amt - paid_amt)
            modes_str = ", ".join(
                sorted({str(p.payment_method).upper() for p in pmts if getattr(p, "payment_method", None)})
            ) or "-"
            rows.append([
                inv.id,
                inv.invoice_number,
                store_names.get(inv.store_id) or "-",
                ord_obj.order_number if ord_obj else "-",
                "Yes" if inv.is_b2b else "No",
                cust_obj.name if cust_obj else "Walk-in",
                (cust_obj.phone if cust_obj and cust_obj.phone else "-"),
                (cust_obj.gstin if cust_obj and getattr(cust_obj, "gstin", None) else "-"),
                inv.status,
                float(inv.subtotal or 0),
                float(inv.discount_amount or 0),
                float(inv.cgst_amount or 0),
                float(inv.sgst_amount or 0),
                float(inv.igst_amount or 0),
                float(total_amt),
                float(paid_amt),
                float(balance_due),
                modes_str,
                inv.created_at.strftime("%Y-%m-%d %H:%M:%S") if inv.created_at else "-",
            ])

        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=effective_store_id,
        )
        ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        if f_clean == "pdf":
            import zipfile

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for inv in invoices:
                    try:
                        pdf_bytes = self.generate_pdf(tenant_id, inv.id, user=user)
                        zf.writestr(f"{inv.invoice_number}.pdf", pdf_bytes)
                    except Exception as exc:
                        logger.warning("Failed to generate PDF for invoice %s: %s", inv.id, exc)
            buf.seek(0)
            return buf, "application/zip", f"invoices_{ts}.zip"
        if f_clean == "excel":
            buf = ExcelExportService().export_to_stream(
                sheet_title="Invoices",
                headers=headers,
                rows=rows,
                branding=branding,
                metadata={
                    "Store": store_names.get(effective_store_id) if effective_store_id else "All Stores",
                    "Status": status or "All",
                    "Total Records": len(rows),
                },
            )
            return buf, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", f"invoices_{ts}.xlsx"
        clean_rows = [
            [c.replace("\x00", "") if isinstance(c, str) else c for c in r]
            for r in rows
        ]
        csv_bytes = build_csv_bytes(
            headers=headers,
            rows=clean_rows,
            branding=branding,
            title="Invoices Export",
            metadata={
                "Store": store_names.get(effective_store_id) if effective_store_id else "All Stores",
                "Status": status or "All",
                "Total Records": len(rows),
            },
        )
        csv_buf = io.BytesIO(csv_bytes)
        csv_buf.seek(0)
        return csv_buf, "text/csv; charset=utf-8", f"invoices_{ts}.csv"

    # Backward-compatible aliases for internal/test callers
    def search_invoices(
        self,
        tenant_id: int,
        invoice_number: str | None = None,
        customer_name: str | None = None,
        mobile: str | None = None,
        gstin: str | None = None,
        payment_status: str | None = None,
        date_from=None,
        date_to=None,
        store_id: int | None = None,
        user: Optional[User] = None,
        system_context: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> list[Invoice]:
        return self.list_invoices(
            tenant_id=tenant_id,
            invoice_number=invoice_number,
            customer_name=customer_name,
            mobile=mobile,
            gstin=gstin,
            payment_status=payment_status,
            date_from=date_from,
            date_to=date_to,
            store_id=store_id,
            user=user,
            system_context=system_context,
            page=page,
            page_size=page_size,
        )

    def search_invoices_with_counts(
        self,
        tenant_id: int,
        invoice_number: str | None = None,
        customer_name: str | None = None,
        mobile: str | None = None,
        gstin: str | None = None,
        payment_status: str | None = None,
        date_from=None,
        date_to=None,
        store_id: int | None = None,
        user: Optional[User] = None,
        system_context: bool = False,
        page: int = 1,
        page_size: int = 50,
    ) -> dict:
        return self.list_invoices_with_counts(
            tenant_id=tenant_id,
            invoice_number=invoice_number,
            customer_name=customer_name,
            mobile=mobile,
            gstin=gstin,
            payment_status=payment_status,
            date_from=date_from,
            date_to=date_to,
            store_id=store_id,
            user=user,
            system_context=system_context,
            page=page,
            page_size=page_size,
        )

    def reprint_invoice(
        self,
        tenant_id: int,
        invoice_id: int,
        printer_type: str = "generic",
        user: Optional[User] = None,
        system_context: bool = False,
        paper_width: Optional[str] = None,
        open_cash_drawer: bool = False,
    ) -> dict:
        invoice = self.get_invoice(
            tenant_id,
            invoice_id,
            user=user,
            system_context=system_context,
        )

        thermal = self.get_thermal_payload(
            tenant_id,
            invoice_id,
            printer_type=printer_type,
            user=user,
            system_context=system_context,
            is_reprint=True,
            paper_width=paper_width,
            open_cash_drawer=open_cash_drawer,
        )

        AuditService(self.db).log(
            tenant_id,
            user.id if user else 0,
            "invoice_reprinted",
            "invoice",
            invoice.id,
            {
                "invoice_number": invoice.invoice_number,
                "printer_type": printer_type,
                "reprinted_at": datetime.utcnow().isoformat(),
            },
        )

        return {
            "invoice": invoice,
            "print_payload": thermal,
        }

    def get_thermal_payload(
        self,
        tenant_id: int,
        invoice_id: int,
        printer_type: str = "generic",
        user: Optional[User] = None,
        system_context: bool = False,
        is_reprint: bool = False,
        paper_width: Optional[str] = None,
        open_cash_drawer: bool = False,
    ) -> dict:
        invoice = self.get_invoice(
            tenant_id,
            invoice_id,
            user=user,
            system_context=system_context,
        )

        order = (
            self.db.query(Order)
            .filter(Order.id == invoice.order_id)
            .first()
        )

        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .first()
        )

        store_id = getattr(invoice, "store_id", None) or (order.store_id if order else None)
        store = (
            self.db.query(Store)
            .filter(Store.id == store_id)
            .first()
            if store_id
            else None
        )

        customer = (
            self.db.query(Customer)
            .filter(Customer.id == order.customer_id)
            .first()
            if order and order.customer_id
            else None
        )

        payments = (
            self.db.query(Payment)
            .filter(Payment.order_id == invoice.order_id)
            .all()
        )

        items = invoice.items or []

        item_payload = []
        mrp_savings_total = Decimal("0.00")
        for i in items:
            prod = self.db.query(Product).filter(Product.id == i.product_id).first() if getattr(i, "product_id", None) else None
            u_price = Decimal(str(i.unit_price or 0))
            qty_d = Decimal(str(i.quantity or 1))
            mrp_val = Decimal(str(prod.mrp)) if (prod and getattr(prod, "mrp", None) is not None) else u_price
            if mrp_val < u_price:
                mrp_val = u_price
            mrp_savings_total += max(Decimal("0.00"), (mrp_val - u_price) * qty_d)
            i_gst_amt = Decimal(str(getattr(i, "gst_amount", 0) or 0))
            i_disc_amt = Decimal(str(getattr(i, "discount_amount", 0) or 0))
            i_gst_rate = getattr(i, "gst_rate", None)
            if i_gst_rate is None and prod is not None:
                i_gst_rate = getattr(prod, "tax_rate", None)
            item_payload.append({
                "product_name": getattr(i, "product_name", None) or (prod.name if prod else "Item"),
                "quantity": i.quantity,
                "gst_rate": i_gst_rate if i_gst_rate is not None else Decimal("0.00"),
                "gst_amount": i_gst_amt,
                "mrp": mrp_val,
                "unit_price": u_price,
                "discount_amount": i_disc_amt,
                "line_amount": max(Decimal("0.00"), Decimal(str(i.total_amount or 0)) - i_gst_amt),
                "total_amount": i.total_amount,
            })

        if not item_payload and order:
            for i in order.items:
                prod = self.db.query(Product).filter(Product.id == i.product_id).first() if getattr(i, "product_id", None) else None
                u_price = Decimal(str(i.unit_price or 0))
                qty_d = Decimal(str(i.quantity or 1))
                mrp_val = Decimal(str(prod.mrp)) if (prod and getattr(prod, "mrp", None) is not None) else u_price
                if mrp_val < u_price:
                    mrp_val = u_price
                mrp_savings_total += max(Decimal("0.00"), (mrp_val - u_price) * qty_d)
                i_tax_amt = Decimal(str(getattr(i, "tax_amount", 0) or 0))
                i_disc_amt = Decimal(str(getattr(i, "discount_amount", 0) or 0))
                i_gst_rate = getattr(i, "tax_rate", None)
                if i_gst_rate is None and prod is not None:
                    i_gst_rate = getattr(prod, "tax_rate", None)
                item_payload.append({
                    "product_name": i.product_name,
                    "quantity": i.quantity,
                    "gst_rate": i_gst_rate if i_gst_rate is not None else Decimal("0.00"),
                    "gst_amount": i_tax_amt,
                    "mrp": mrp_val,
                    "unit_price": u_price,
                    "discount_amount": i_disc_amt,
                    "line_amount": max(Decimal("0.00"), (qty_d * u_price - i_disc_amt)).quantize(Decimal("0.01")),
                    "total_amount": (
                        getattr(i, "total", None)
                        if getattr(i, "total", None) is not None
                        else max(Decimal("0.00"), getattr(i, "total_amount", Decimal("0.00")) - i_tax_amt)
                    ),
                })

        # Resolve branding from DocumentSettings hierarchy
        from app.services.document_settings_service import DocumentSettingsService
        _store_id = store.id if store else (order.store_id if order else None)
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=_store_id,
        )

        from app.utils.pdf_generator import _build_qr_payload
        from app.utils.thermal_printer import resolve_paper_width

        eff_pw = resolve_paper_width(paper_width, branding.document_template)
        qr_data = (
            _build_qr_payload(
                invoice,
                store,
                customer,
                seller_gstin=(branding.gstin if branding.show_gstin else ""),
                upi_id=branding.upi_id,
                upi_payee_name=branding.upi_payee_name,
                payment_status=invoice.status,
            )
            if branding.show_qr
            else None
        )
        cashier = self.db.query(User).filter(User.id == order.user_id).first() if order and order.user_id else user
        cashier_name = (
            cashier.full_name.strip()
            if cashier and getattr(cashier, "full_name", None) and cashier.full_name.strip()
            else (cashier.email if cashier and getattr(cashier, "email", None) else None)
        )

        completed_pmts = [
            p for p in payments
            if str(getattr(p, "status", "") or "").lower() in ("completed", "paid", "captured", "success")
        ]
        paid_sum = sum(Decimal(str(p.amount or 0)) for p in completed_pmts)
        tendered_vals = [Decimal(str(p.amount_tendered)) for p in payments if getattr(p, "amount_tendered", None) is not None]
        change_vals = [Decimal(str(p.change_due)) for p in payments if getattr(p, "change_due", None) is not None]
        txn_ids = [
            str(getattr(p, "transaction_id", None) or getattr(p, "gateway_transaction_id", None))
            for p in payments
            if getattr(p, "transaction_id", None) or getattr(p, "gateway_transaction_id", None)
        ]

        return generate_thermal_payload(
            invoice_number=invoice.invoice_number,
            store_name=(
                branding.business_name
                or (store.name if store else (tenant.name if tenant else "Store"))
            ),
            items=item_payload,
            subtotal=invoice.subtotal,
            discount=invoice.discount_amount,
            cgst=invoice.cgst_amount,
            sgst=invoice.sgst_amount,
            igst=invoice.igst_amount,
            grand_total=invoice.total_amount,
            payment_modes=(
                ["Refunded"]
                if invoice.status.lower() == "refunded"
                else [p.payment_method for p in payments]
            ),
            customer_name=(
                customer.name
                if customer
                else None
            ),
            customer_mobile=(
                customer.phone
                if customer
                else None
            ),
            gstin=(branding.gstin if branding.show_gstin else None),
            printer_type=printer_type,
            is_reprint=is_reprint,
            store_address=branding.address or (store.address if store and store.address else (tenant.address if tenant else None)),
            store_phone=branding.phone or (store.phone if store and store.phone else (tenant.phone if tenant else None)),
            footer_text=branding.footer_text,
            terms_and_conditions=branding.terms_and_conditions,
            paper_width=eff_pw,
            qr_data=qr_data,
            branch_name=branding.branch_name,
            cashier_name=cashier_name,
            round_off=getattr(order, "round_off", Decimal("0.00")) if order else Decimal("0.00"),
            paid_amount=paid_sum,
            amount_tendered=sum(tendered_vals) if tendered_vals else None,
            change_due=sum(change_vals) if change_vals else None,
            transaction_id=" / ".join(dict.fromkeys(txn_ids)) if txn_ids else None,
            open_cash_drawer=open_cash_drawer,
        )

    def _find_logo_file(self, logo_url: Optional[str]):
        if not logo_url:
            return None
        from pathlib import Path as _Path
        raw = str(logo_url).strip().lstrip("/")
        if raw.startswith("uploads/"):
            sub = raw[len("uploads/"):]
        elif raw.startswith("/uploads/"):
            sub = raw[len("/uploads/"):]
        else:
            sub = raw

        candidates = [
            _Path(raw).resolve(),
            (_Path("retail-saas") / raw).resolve(),
            (_Path(__file__).resolve().parents[2] / "uploads" / sub).resolve(),
            (_Path(__file__).resolve().parents[3] / "uploads" / sub).resolve(),
            (_Path(__file__).resolve().parents[1] / "uploads" / sub).resolve(),
        ]
        for c in candidates:
            if c.is_file():
                return c
        return None

    def _generate_thermal_image(self, ctx: Dict[str, Any]) -> bytes:
        from app.utils.thermal_printer import render_thermal_png
        return render_thermal_png(ctx, logo_finder=self._find_logo_file, paper_width=ctx.get("paper_width"))

    def _generate_thermal_html(self, ctx: Dict[str, Any], auto_print: bool = False) -> str:
        from app.utils.thermal_printer import render_thermal_html
        return render_thermal_html(ctx, auto_print=auto_print, logo_finder=self._find_logo_file, paper_width=ctx.get("paper_width"))

    def _generate_thermal_text(self, ctx: Dict[str, Any], printer_type: str = "generic") -> str:
        from app.utils.thermal_printer import render_thermal_text_from_ctx
        body = render_thermal_text_from_ctx(ctx, printer_type=printer_type, paper_width=ctx.get("paper_width"))
        return body + "\n\n\n\x1b\x69"

    def _generate_thermal_pdf(self, ctx: Dict[str, Any]) -> bytes:
        from app.utils.thermal_printer import render_thermal_pdf
        return render_thermal_pdf(ctx, logo_finder=self._find_logo_file, paper_width=ctx.get("paper_width"))

    def export_invoice_thermal(
        self,
        user: User,
        invoice_id: int,
        mode: Any = "preview",
        printer_type: str = "generic",
        is_reprint: bool = False,
        base_url: Optional[str] = None,
        paper_width: Optional[str] = None,
        open_cash_drawer: bool = False,
        raster: bool = True,
    ) -> Response:
        invoice = self.get_invoice(
            user.tenant_id,
            invoice_id,
            user=user,
        )

        order = self.db.query(Order).filter(Order.id == invoice.order_id).first() if invoice.order_id else None
        tenant = self.db.query(Tenant).filter(Tenant.id == user.tenant_id).first()
        _resolved_store_id = (order.store_id if order and order.store_id else None) or getattr(invoice, "store_id", None)
        store = self.db.query(Store).filter(Store.id == _resolved_store_id).first() if _resolved_store_id else None
        _resolved_customer_id = getattr(invoice, "customer_id", None) or (order.customer_id if order else None)
        customer = self.db.query(Customer).filter(Customer.id == _resolved_customer_id).first() if _resolved_customer_id else None
        payments = self.db.query(Payment).filter(Payment.order_id == invoice.order_id).all() if invoice.order_id else []
        cashier = self.db.query(User).filter(User.id == order.user_id).first() if order and order.user_id else user

        item_list = []
        mrp_savings_total = Decimal("0.00")
        for itm in (invoice.items or []):
            prod = self.db.query(Product).filter(Product.id == itm.product_id).first() if getattr(itm, "product_id", None) else None
            p_name = getattr(itm, "product_name", None) or (prod.name if prod else "Item")
            u_price = Decimal(str(itm.unit_price or 0))
            qty_d = Decimal(str(itm.quantity or 1))
            mrp_val = Decimal(str(prod.mrp)) if (prod and getattr(prod, "mrp", None) is not None) else u_price
            if mrp_val < u_price:
                mrp_val = u_price
            mrp_savings_total += max(Decimal("0.00"), (mrp_val - u_price) * qty_d)
            i_gst_amt = Decimal(str(getattr(itm, "gst_amount", 0) or 0))
            i_disc_amt = Decimal(str(getattr(itm, "discount_amount", 0) or 0))
            i_gst_rate = getattr(itm, "gst_rate", None)
            if i_gst_rate is None and prod is not None:
                i_gst_rate = getattr(prod, "tax_rate", None)
            item_list.append({
                "product_name": p_name,
                "quantity": itm.quantity,
                "gst_rate": i_gst_rate if i_gst_rate is not None else Decimal("0.00"),
                "gst_amount": i_gst_amt,
                "mrp": mrp_val,
                "unit_price": u_price,
                "discount_amount": i_disc_amt,
                "line_amount": max(Decimal("0.00"), Decimal(str(itm.total_amount or 0)) - i_gst_amt),
                "total_amount": itm.total_amount,
            })
        if not item_list and order and order.items:
            for itm in order.items:
                prod = self.db.query(Product).filter(Product.id == itm.product_id).first() if getattr(itm, "product_id", None) else None
                u_price = Decimal(str(itm.unit_price or 0))
                qty_d = Decimal(str(itm.quantity or 1))
                mrp_val = Decimal(str(prod.mrp)) if (prod and getattr(prod, "mrp", None) is not None) else u_price
                if mrp_val < u_price:
                    mrp_val = u_price
                mrp_savings_total += max(Decimal("0.00"), (mrp_val - u_price) * qty_d)
                i_tax_amt = Decimal(str(getattr(itm, "tax_amount", 0) or 0))
                i_disc_amt = Decimal(str(getattr(itm, "discount_amount", 0) or 0))
                i_gst_rate = getattr(itm, "tax_rate", None)
                if i_gst_rate is None and prod is not None:
                    i_gst_rate = getattr(prod, "tax_rate", None)
                item_list.append({
                    "product_name": itm.product_name,
                    "quantity": itm.quantity,
                    "gst_rate": i_gst_rate if i_gst_rate is not None else Decimal("0.00"),
                    "gst_amount": i_tax_amt,
                    "mrp": mrp_val,
                    "unit_price": u_price,
                    "discount_amount": i_disc_amt,
                    "line_amount": max(Decimal("0.00"), (qty_d * u_price - i_disc_amt)).quantize(Decimal("0.01")),
                    "total_amount": itm.total,
                })

        total_mrp_savings = (mrp_savings_total + Decimal(str(invoice.discount_amount or 0))).quantize(Decimal("0.01"))

        # Resolve branding from DocumentSettings hierarchy
        from app.services.document_settings_service import DocumentSettingsService
        from app.utils.pdf_generator import _build_qr_payload
        from app.utils.public_links import create_public_invoice_token

        _store_id = store.id if store else getattr(invoice, "store_id", None)
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=user.tenant_id,
            store_id=_store_id,
        )

        completed_pmts = [
            p for p in payments
            if str(getattr(p, "status", "") or "").lower() in ("completed", "paid", "captured", "success")
        ]
        paid_sum = sum(Decimal(str(p.amount or 0)) for p in completed_pmts)
        inv_status_u = str(getattr(invoice, "status", "") or "").upper()
        if inv_status_u == "PAID" or (paid_sum >= Decimal(str(invoice.total_amount or 0)) and Decimal(str(invoice.total_amount or 0)) > 0):
            eff_pay_status = "PAID"
        elif paid_sum > 0:
            eff_pay_status = "PARTIAL"
        else:
            eff_pay_status = inv_status_u or "UNPAID"

        public_pdf_url = None
        if base_url:
            tok = create_public_invoice_token(invoice.id, invoice.tenant_id)
            public_pdf_url = f"{base_url.rstrip('/')}/api/v1/invoices/{invoice.id}/public-pdf?token={tok}&document_type=bill"

        qr_data = _build_qr_payload(
            invoice,
            store,
            customer,
            seller_gstin=(branding.gstin if branding.show_gstin else ""),
            upi_id=branding.upi_id,
            upi_payee_name=branding.upi_payee_name,
            payment_status=eff_pay_status,
            public_pdf_url=public_pdf_url,
        )

        tendered_vals = [Decimal(str(p.amount_tendered)) for p in payments if getattr(p, "amount_tendered", None) is not None]
        change_vals = [Decimal(str(p.change_due)) for p in payments if getattr(p, "change_due", None) is not None]
        txn_ids = [
            str(getattr(p, "transaction_id", None) or getattr(p, "gateway_transaction_id", None))
            for p in payments
            if getattr(p, "transaction_id", None) or getattr(p, "gateway_transaction_id", None)
        ]

        from app.utils.thermal_printer import resolve_paper_width
        eff_pw = resolve_paper_width(paper_width, branding.document_template)

        receipt_context = {
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "doc_number_label": "Bill No",
            "document_template": branding.document_template,
            "paper_width": eff_pw,
            "store_name": branding.business_name or (store.name if store else (tenant.name if tenant else "Retail Store")),
            "branch_name": branding.branch_name or (store.name if store else ""),
            "store_address": branding.address or (store.address if store and store.address else (tenant.address if tenant else None)),
            "store_city": branding.city or (store.city if store else None),
            "store_state": branding.state or (store.state if store else None),
            "store_pincode": branding.pincode or (store.pincode if store else None),
            "store_phone": branding.phone or (store.phone if store and store.phone else (tenant.phone if tenant else None)),
            "gstin": branding.gstin if branding.show_gstin else None,
            "logo_url": branding.logo_url,
            "currency_symbol": branding.currency_symbol or "₹",
            "date_format": branding.date_format or "DD/MM/YYYY",
            "time_format": branding.time_format or "12h",
            "footer_text": branding.footer_text,
            "terms_and_conditions": branding.terms_and_conditions,
            "created_at": invoice.created_at,
            "cashier_name": (
                cashier.full_name.strip()
                if cashier and getattr(cashier, "full_name", None) and cashier.full_name.strip()
                else (cashier.email if cashier and getattr(cashier, "email", None) else None)
            ),
            "customer_name": customer.name if customer else None,
            "customer_mobile": customer.phone if customer else None,
            "items": item_list,
            "subtotal": invoice.subtotal,
            "discount_amount": invoice.discount_amount or Decimal("0.00"),
            "total_mrp_savings": total_mrp_savings,
            "round_off": (
                getattr(order, "round_off", None)
                if order and getattr(order, "round_off", None) is not None
                else (
                    (
                        Decimal(str(invoice.total_amount or 0))
                        - (
                            Decimal(str(invoice.subtotal or 0))
                            - Decimal(str(invoice.discount_amount or 0))
                            + Decimal(str(invoice.cgst_amount or 0))
                            + Decimal(str(invoice.sgst_amount or 0))
                            + Decimal(str(invoice.igst_amount or 0))
                        )
                    )
                    if abs(
                        Decimal(str(invoice.total_amount or 0))
                        - (
                            Decimal(str(invoice.subtotal or 0))
                            - Decimal(str(invoice.discount_amount or 0))
                            + Decimal(str(invoice.cgst_amount or 0))
                            + Decimal(str(invoice.sgst_amount or 0))
                            + Decimal(str(invoice.igst_amount or 0))
                        )
                    ) <= Decimal("1.00")
                    else Decimal("0.00")
                )
            ),
            "gst_amount": getattr(invoice, "gst_amount", Decimal("0.00")) or Decimal("0.00"),
            "cgst_amount": invoice.cgst_amount or Decimal("0.00"),
            "sgst_amount": invoice.sgst_amount or Decimal("0.00"),
            "igst_amount": invoice.igst_amount or Decimal("0.00"),
            "total_amount": invoice.total_amount,
            "payment_modes": [p.payment_method for p in payments] if payments else (["UNPAID"] if eff_pay_status != "PAID" else ["CASH"]),
            "paid_amount": paid_sum,
            "amount_tendered": sum(tendered_vals) if tendered_vals else None,
            "change_due": sum(change_vals) if change_vals else None,
            "transaction_id": " / ".join(dict.fromkeys(txn_ids)) if txn_ids else None,
            "show_qr": branding.show_qr,
            "qr_data": qr_data,
            "is_reprint": is_reprint,
        }

        if is_reprint:
            AuditService(self.db).log(
                user.tenant_id,
                user.id,
                "invoice_reprinted",
                "invoice",
                invoice.id,
                {
                    "invoice_number": invoice.invoice_number,
                    "printer_type": printer_type,
                    "mode": str(mode),
                    "reprinted_at": datetime.utcnow().isoformat(),
                },
            )

        mode_val = str(getattr(mode, "value", mode) or "preview").lower().strip()

        # 1. Preview mode (Default) -> Visual 80mm receipt PNG rendered directly in Swagger UI
        if mode_val == InvoiceThermalMode.preview.value:
            img_bytes = self._generate_thermal_image(receipt_context)
            return Response(
                content=img_bytes,
                media_type="image/png",
                headers={
                    "Content-Disposition": f"inline; filename=invoice_{invoice.invoice_number}_thermal.png",
                    "X-Invoice-Print-Type": "80mm-PNG-Preview",
                },
            )

        # 2. View mode -> Inline styled HTML page with auto-print dialog
        if mode_val == InvoiceThermalMode.view.value:
            html_content = self._generate_thermal_html(receipt_context, auto_print=True)
            return HTMLResponse(
                content=html_content,
                status_code=200,
                headers={"Content-Disposition": f"inline; filename=invoice_{invoice.invoice_number}_thermal.html"},
            )

        # 3. PDF mode -> 80mm/58mm Thermal Receipt PDF download
        if mode_val == InvoiceThermalMode.pdf.value:
            pdf_bytes = self._generate_thermal_pdf(receipt_context)
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f"attachment; filename=invoice_{invoice.invoice_number}_thermal.pdf",
                    "X-Invoice-Print-Type": f"{eff_pw}-PDF",
                },
            )

        # 4. Binary ESC/POS mode -> Ready-to-print raw ESC/POS stream (universal raster + fallback native)
        if mode_val == InvoiceThermalMode.escpos.value:
            from app.utils.thermal_printer import build_escpos_binary_from_ctx, render_escpos_raster_bytes
            if raster:
                png_bytes = self._generate_thermal_image(receipt_context)
                raw_bin = render_escpos_raster_bytes(
                    png_bytes,
                    cut=True,
                    open_cash_drawer=open_cash_drawer,
                )
            else:
                raw_bin = build_escpos_binary_from_ctx(
                    receipt_context,
                    printer_type=printer_type,
                    paper_width=eff_pw,
                    open_cash_drawer=open_cash_drawer,
                )
            return Response(
                content=raw_bin,
                media_type="application/octet-stream",
                headers={
                    "Content-Disposition": f"attachment; filename=invoice_{invoice.invoice_number}_escpos.bin",
                    "X-Invoice-Print-Type": f"ESC/POS-{'Raster' if raster else 'Native'}-{eff_pw}",
                },
            )

        # 6. JSON mode -> Structured JSON payload with HTML, text & ready ESC/POS byte streams
        if mode_val == InvoiceThermalMode.json.value:
            import base64 as _b64
            from app.utils.thermal_printer import build_escpos_binary_from_ctx, render_escpos_raster_bytes

            text_payload = self._generate_thermal_text(receipt_context, printer_type=printer_type)
            html_content = self._generate_thermal_html(receipt_context, auto_print=False)
            native_bin = build_escpos_binary_from_ctx(
                receipt_context,
                printer_type=printer_type,
                paper_width=eff_pw,
                open_cash_drawer=open_cash_drawer,
            )
            png_bytes = self._generate_thermal_image(receipt_context)
            raster_bin = render_escpos_raster_bytes(
                png_bytes,
                cut=True,
                open_cash_drawer=open_cash_drawer,
            )
            response_data = InvoiceThermalResponse(
                success=True,
                message="Invoice thermal receipt generated successfully",
                invoice_id=invoice.id,
                invoice_number=invoice.invoice_number,
                store_name=receipt_context["store_name"],
                grand_total=invoice.total_amount,
                is_reprint=is_reprint,
                printer_type=printer_type,
                paper_width_mm=58 if eff_pw == "58mm" else 80,
                text_payload=text_payload,
                html=html_content,
                escpos_base64=_b64.b64encode(native_bin).decode("ascii"),
                escpos_hex=native_bin.hex(),
                raster_escpos_base64=_b64.b64encode(raster_bin).decode("ascii"),
            )
            return JSONResponse(content=response_data.model_dump(mode="json"))

        # 7. Text mode -> Raw ESC/POS text printer stream
        text_payload = self._generate_thermal_text(receipt_context, printer_type=printer_type)
        return Response(
            content=text_payload.encode("utf-8"),
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f"inline; filename=invoice_{invoice.invoice_number}_thermal.txt",
                "X-Invoice-Print-Type": "ESC/POS",
            },
        )


    def generate_pdf(
        self,
        tenant_id: int,
        invoice_id: int,
        document_type: str = "invoice",
        user: Optional[User] = None,
        system_context: bool = False,
        base_url: Optional[str] = None,
    ) -> bytes:
        invoice = self.get_invoice(
            tenant_id,
            invoice_id,
            user=user,
            system_context=system_context,
        )

        order = (
            self.db.query(Order)
            .filter(Order.id == invoice.order_id)
            .first()
        )

        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .first()
        )

        if not tenant:
            raise NotFoundException("Tenant not found")

        store_id = getattr(invoice, "store_id", None) or (order.store_id if order else None)
        store = (
            self.db.query(Store)
            .filter(Store.id == store_id)
            .first()
            if store_id
            else None
        )

        customer = (
            self.db.query(Customer)
            .filter(Customer.id == order.customer_id)
            .first()
            if order and order.customer_id
            else None
        )

        payments = (
            self.db.query(Payment)
            .filter(Payment.order_id == invoice.order_id)
            .all()
        )

        total_amt = Decimal(str(invoice.total_amount or 0))
        paid_sum = sum(
            (
                Decimal(str(p.amount or 0))
                for p in payments
                if str(getattr(p, "status", "completed") or "completed").lower()
                in ("completed", "paid", "captured", "success")
            ),
            Decimal("0.00"),
        )

        inv_status = str(getattr(invoice, "status", "") or "").lower().strip()
        if inv_status in ("void", "cancelled", "refunded", "draft", "unpaid", "pending"):
            payment_status = inv_status.upper()
        elif inv_status in ("partial", "partially_paid"):
            payment_status = "PARTIAL"
        elif payments:
            if paid_sum >= total_amt and total_amt > 0:
                payment_status = "PAID"
            elif paid_sum > 0:
                payment_status = "PARTIAL"
            elif inv_status == "paid":
                payment_status = "PAID"
            else:
                payment_status = "UNPAID"
        elif inv_status == "paid":
            payment_status = "PAID"
        else:
            payment_status = "UNPAID"

        if payment_status == "PAID" and paid_sum < total_amt:
            paid_sum = total_amt
        balance_due = max(Decimal("0.00"), total_amt - paid_sum)

        # Use DocumentSettingsService and DocumentRenderer for PDF generation
        from app.services.document_settings_service import DocumentSettingsService
        from app.services.document_renderer_service import DocumentRenderer
        from app.utils.pdf_generator import _build_qr_payload
        from app.utils.public_links import create_public_invoice_token

        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant.id,
            store_id=store_id,
        )

        public_pdf_url = None
        if base_url:
            tok = create_public_invoice_token(invoice.id, invoice.tenant_id)
            doc_q = "bill" if document_type == "bill" else "invoice"
            public_pdf_url = f"{base_url.rstrip('/')}/api/v1/invoices/{invoice.id}/public-pdf?token={tok}&document_type={doc_q}"

        qr_data = _build_qr_payload(
            invoice,
            store,
            customer,
            seller_gstin=(branding.gstin if branding.show_gstin else ""),
            upi_id=branding.upi_id,
            upi_payee_name=branding.upi_payee_name,
            payment_status=payment_status,
            public_pdf_url=public_pdf_url,
            payable_amount=balance_due,
            currency=(branding.currency if branding and getattr(branding, "currency", None) else "INR"),
        )

        cashier_name = ""
        if order and order.user_id:
            cashier_user = self.db.query(User).filter(User.id == order.user_id).first()
            if cashier_user:
                cashier_name = cashier_user.full_name or cashier_user.email or ""

        place_of_supply = (
            (customer.state if customer and getattr(customer, "state", None) else "")
            or (store.state if store and getattr(store, "state", None) else "")
            or (branding.state or "")
        )

        data = {
            "invoice_number": invoice.invoice_number,
            "order_number": order.order_number if order else getattr(invoice, "invoice_number", ""),
            "created_at": invoice.created_at,
            "order_date": order.created_at if order else invoice.created_at,
            "payment_status": payment_status,
            "place_of_supply": place_of_supply,
            "round_off": float(getattr(order, "round_off", 0) or 0) if order else 0.0,
            "subtotal": float(invoice.subtotal),
            "discount_amount": float(invoice.discount_amount),
            "cgst_amount": float(invoice.cgst_amount),
            "sgst_amount": float(invoice.sgst_amount),
            "igst_amount": float(invoice.igst_amount),
            "total_amount": float(invoice.total_amount),
            "total": float(invoice.total_amount),
            "paid_amount": float(paid_sum),
            "balance_due": float(balance_due),
            "qr_data": qr_data,
            "is_b2b": bool(customer and customer.gstin),
            "cashier": cashier_name,
            "store_name": (branding.business_name if branding and branding.business_name else "") or (store.name if store else ""),
            "branch_name": (branding.branch_name if branding and branding.branch_name else "") or (store.name if store else ""),
            "store_address": (branding.address if branding and branding.address else "") or (store.address if store else ""),
            "store_phone": (branding.phone if branding and branding.phone else "") or (store.phone if store else ""),
            "store_gstin": (branding.gstin if branding and branding.gstin else "") or (store.gstin if store else ""),
            "customer": {
                "name": customer.name if customer else "Walk-in Customer",
                "phone": customer.phone if customer else "",
                "address": customer.address if customer else "",
                "city": getattr(customer, "city", "") or "",
                "state": getattr(customer, "state", "") or "",
                "pincode": getattr(customer, "pincode", "") or "",
                "shipping_address": (getattr(order, "delivery_address", None) or getattr(order, "shipping_address", None) or "") if order else "",
                "gstin": customer.gstin if customer else "",
            } if customer else None,
            "items": self._invoice_pdf_items(invoice, order),
            "payments": [
                {
                    "method": p.payment_method,
                    "amount": float(p.amount),
                    "transaction_id": p.transaction_id,
                }
                for p in payments
            ],
        }
        renderer = DocumentRenderer()
        pdf_bytes = renderer.render(document_type, data, branding)

        if (
            settings.AWS_S3_BUCKET
            and settings.AWS_ACCESS_KEY_ID
        ):
            try:
                self._upload_to_s3(
                    invoice,
                    pdf_bytes,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to upload invoice %s PDF to S3: %s",
                    invoice.invoice_number,
                    exc,
                )

        return pdf_bytes

    def _fetch_linked_returns(
        self,
        tenant_id: int,
        invoice_id: Optional[int],
        refund: Optional[Refund] = None,
        credit_note: Optional[CreditNote] = None,
        return_id: Optional[int] = None,
        include_product: bool = False,
    ) -> list[InvoiceItemReturn]:
        """Fetch return rows strictly scoped to tenant and invoice without cross-refund or cross-credit-note leakage."""
        from sqlalchemy.orm import joinedload

        if refund is not None and refund.tenant_id != tenant_id:
            return []
        if credit_note is not None and credit_note.tenant_id != tenant_id:
            return []
        if refund is not None and invoice_id is not None and refund.invoice_id != invoice_id:
            return []
        if credit_note is not None and invoice_id is not None and credit_note.invoice_id != invoice_id:
            return []
        if refund is not None and credit_note is not None:
            if getattr(credit_note, "refund_id", None) is not None and credit_note.refund_id != refund.id:
                return []
            if refund.invoice_id != credit_note.invoice_id:
                return []

        expected_invoice_id = invoice_id
        if expected_invoice_id is None and credit_note is not None:
            expected_invoice_id = credit_note.invoice_id
        if expected_invoice_id is None and refund is not None:
            expected_invoice_id = refund.invoice_id
        if expected_invoice_id is None:
            return []

        conds = []
        if refund is not None:
            conds.append(InvoiceItemReturn.refund_id == refund.id)
        if credit_note is not None:
            conds.append(InvoiceItemReturn.credit_note_id == credit_note.id)
            if getattr(credit_note, "return_id", None):
                conds.append(InvoiceItemReturn.id == credit_note.return_id)
        if return_id is not None:
            conds.append(InvoiceItemReturn.id == return_id)

        if not conds:
            return []

        filters = [
            InvoiceItemReturn.tenant_id == tenant_id,
            InvoiceItemReturn.invoice_id == expected_invoice_id,
            or_(*conds),
        ]
        if refund is not None:
            filters.append(
                or_(InvoiceItemReturn.refund_id.is_(None), InvoiceItemReturn.refund_id == refund.id)
            )
        elif credit_note is not None and getattr(credit_note, "refund_id", None) is not None:
            filters.append(
                or_(InvoiceItemReturn.refund_id.is_(None), InvoiceItemReturn.refund_id == credit_note.refund_id)
            )

        if credit_note is not None:
            filters.append(
                or_(InvoiceItemReturn.credit_note_id.is_(None), InvoiceItemReturn.credit_note_id == credit_note.id)
            )
        else:
            filters.append(InvoiceItemReturn.credit_note_id.is_(None))

        load_opts = [joinedload(InvoiceItemReturn.invoice_item)]
        if include_product:
            load_opts.append(joinedload(InvoiceItemReturn.product))

        return (
            self.db.query(InvoiceItemReturn)
            .options(*load_opts)
            .filter(*filters)
            .order_by(InvoiceItemReturn.id.asc())
            .all()
        )

    def _resolve_refund_items(
        self,
        tenant_id: int,
        refund: Optional[Refund],
        invoice: Optional[Invoice],
        order: Optional[Order] = None,
        credit_note: Optional[CreditNote] = None,
    ) -> list[dict]:
        """Resolve real returned items from InvoiceItemReturn, or full-invoice items when safely applicable."""
        invoice_id = (
            invoice.id
            if invoice is not None
            else (
                credit_note.invoice_id
                if credit_note is not None
                else (refund.invoice_id if refund is not None else None)
            )
        )
        return_rows = self._fetch_linked_returns(
            tenant_id=tenant_id,
            invoice_id=invoice_id,
            refund=refund,
            credit_note=credit_note,
            include_product=True,
        )

        target_amt = (
            Decimal(str(credit_note.refund_amount)).quantize(Decimal("0.01"))
            if credit_note is not None and credit_note.refund_amount is not None
            else (
                Decimal(str(refund.refund_amount)).quantize(Decimal("0.01"))
                if refund is not None and refund.refund_amount is not None
                else Decimal("0.00")
            )
        )

        if return_rows:
            ret_tot_sum = sum(
                (Decimal(str(r.total_amount or 0)).quantize(Decimal("0.01")) for r in return_rows),
                Decimal("0.00"),
            )
            if target_amt > Decimal("0.00") and abs(ret_tot_sum - target_amt) > Decimal("0.05"):
                return []
            resolved: list[dict] = []
            for ret in return_rows:
                inv_item = getattr(ret, "invoice_item", None)
                prod = getattr(ret, "product", None)
                p_name = (
                    (inv_item.product_name if inv_item and getattr(inv_item, "product_name", None) else None)
                    or (prod.name if prod else None)
                    or f"Product #{ret.product_id}"
                )
                hsn = (
                    (inv_item.hsn_code if inv_item and getattr(inv_item, "hsn_code", None) else None)
                    or (prod.hsn_code if prod and getattr(prod, "hsn_code", None) else None)
                    or "-"
                )
                resolved.append(
                    {
                        "product_name": p_name,
                        "hsn_code": hsn,
                        "quantity": Decimal(str(ret.quantity or 0)),
                        "unit_price": Decimal(str(ret.unit_price or 0)),
                        "gst_amount": Decimal(str(ret.tax_amount or 0)),
                        "total_amount": Decimal(str(ret.total_amount or 0)),
                        "condition": ret.condition,
                    }
                )
            return resolved

        if credit_note is not None:
            if getattr(credit_note, "return_id", None) is not None:
                return []
            raw_notes = (getattr(credit_note, "notes", None) or "").strip()
            if raw_notes.startswith("GST allocation unavailable:"):
                return []

        if (
            invoice is not None
            and invoice.total_amount is not None
            and abs(target_amt - Decimal(str(invoice.total_amount))) <= Decimal("0.05")
        ):
            has_invoice_returns = (
                self.db.query(InvoiceItemReturn.id)
                .filter(
                    InvoiceItemReturn.tenant_id == tenant_id,
                    InvoiceItemReturn.invoice_id == invoice.id,
                )
                .first()
                is not None
            )
            if not has_invoice_returns:
                return self._invoice_pdf_items(invoice, order)

        return []

    def _credit_note_gst_from_returns(
        self,
        invoice: Invoice,
        return_rows: list[InvoiceItemReturn],
    ) -> Optional[dict[str, Decimal]]:
        """Compute CGST/SGST/IGST strictly from returned InvoiceItem records; never invent or equally split missing GST."""
        if not return_rows or invoice is None:
            return None

        total_cgst = Decimal("0.00")
        total_sgst = Decimal("0.00")
        total_igst = Decimal("0.00")
        total_ret_tax = Decimal("0.00")
        qty_by_item: dict[int, Decimal] = {}

        for ret in return_rows:
            if (
                getattr(ret, "tenant_id", None) != invoice.tenant_id
                or getattr(ret, "invoice_id", None) != invoice.id
            ):
                return None

            inv_item = getattr(ret, "invoice_item", None)
            if inv_item is None and getattr(ret, "invoice_item_id", None):
                inv_item = (
                    self.db.query(InvoiceItem)
                    .filter(
                        InvoiceItem.id == ret.invoice_item_id,
                        InvoiceItem.invoice_id == invoice.id,
                    )
                    .first()
                )
            if inv_item is None or getattr(inv_item, "invoice_id", None) != invoice.id:
                return None
            if (
                getattr(ret, "invoice_item_id", None) is not None
                and getattr(inv_item, "id", None) is not None
                and inv_item.id != ret.invoice_item_id
            ):
                return None

            ret_tax = Decimal(str(getattr(ret, "tax_amount", None) or 0)).quantize(Decimal("0.01"))
            ret_qty = Decimal(str(getattr(ret, "quantity", None) or 0))
            item_qty = Decimal(str(getattr(inv_item, "quantity", None) or 0))
            if (
                ret_qty <= Decimal("0")
                or item_qty <= Decimal("0")
                or ret_qty > item_qty
                or ret_tax < Decimal("0")
            ):
                return None
            inv_item_pk = getattr(inv_item, "id", None)
            if inv_item_pk is not None:
                cum_qty = qty_by_item.get(inv_item_pk, Decimal("0")) + ret_qty
                if cum_qty > item_qty:
                    return None
                qty_by_item[inv_item_pk] = cum_qty

            item_cgst = Decimal(str(getattr(inv_item, "cgst_amount", None) or 0))
            item_sgst = Decimal(str(getattr(inv_item, "sgst_amount", None) or 0))
            item_igst = Decimal(str(getattr(inv_item, "igst_amount", None) or 0))
            if item_cgst < Decimal("0") or item_sgst < Decimal("0") or item_igst < Decimal("0"):
                return None

            item_comp_sum = (item_cgst + item_sgst + item_igst).quantize(Decimal("0.01"))
            raw_item_gst = getattr(inv_item, "gst_amount", None)
            item_gst_amt = Decimal(str(raw_item_gst or 0)).quantize(Decimal("0.01"))
            if raw_item_gst is not None and abs(item_comp_sum - item_gst_amt) > Decimal("0.01"):
                return None

            if item_comp_sum == Decimal("0.00"):
                if ret_tax > Decimal("0.00") or item_gst_amt > Decimal("0.00"):
                    return None
                continue

            has_intra = item_cgst > Decimal("0") or item_sgst > Decimal("0")
            has_inter = item_igst > Decimal("0")
            if has_intra and has_inter:
                return None

            ratio = ret_qty / item_qty
            r_cgst = (item_cgst * ratio).quantize(Decimal("0.01"))
            r_sgst = (item_sgst * ratio).quantize(Decimal("0.01"))
            r_igst = (item_igst * ratio).quantize(Decimal("0.01"))
            row_comp_sum = (r_cgst + r_sgst + r_igst).quantize(Decimal("0.01"))

            if abs(row_comp_sum - ret_tax) > Decimal("0.01"):
                return None

            total_cgst += r_cgst
            total_sgst += r_sgst
            total_igst += r_igst
            total_ret_tax += ret_tax

        total_cgst = total_cgst.quantize(Decimal("0.01"))
        total_sgst = total_sgst.quantize(Decimal("0.01"))
        total_igst = total_igst.quantize(Decimal("0.01"))
        calc_total = (total_cgst + total_sgst + total_igst).quantize(Decimal("0.01"))
        total_ret_tax = total_ret_tax.quantize(Decimal("0.01"))

        if abs(calc_total - total_ret_tax) > Decimal("0.01"):
            return None
        if total_igst > Decimal("0.00") and (total_cgst > Decimal("0.00") or total_sgst > Decimal("0.00")):
            return None

        return {
            "cgst_amount": total_cgst,
            "sgst_amount": total_sgst,
            "igst_amount": total_igst,
        }

    @staticmethod
    def _extract_credit_note_notes_parts(raw_notes: Optional[str]) -> tuple[bool, Optional[str]]:
        """Separate internal GST-unavailable marker from optional customer-facing Credit Note notes."""
        clean = (raw_notes or "").strip()
        if not clean:
            return False, None
        if clean.startswith("GST allocation unavailable:"):
            if " | Note: " in clean:
                user_part = clean.split(" | Note: ", 1)[1].strip()
                return True, (user_part or None)
            return True, None
        return False, clean

    def _resolve_credit_note_gst_display(
        self,
        tenant_id: int,
        credit_note: CreditNote,
        invoice: Optional[Invoice],
        refund: Optional[Refund],
        tax_marker_unavailable: bool,
    ) -> tuple[bool, Optional[str], Optional[Decimal], Optional[Decimal], Optional[Decimal], bool]:
        """Resolve verified CGST/SGST/IGST breakdown or honest unavailable state for Credit Note PDF/thermal views."""
        refund_dec = Decimal(str(credit_note.refund_amount or 0)).quantize(Decimal("0.01"))
        cn_cgst: Optional[Decimal] = None
        cn_sgst: Optional[Decimal] = None
        cn_igst: Optional[Decimal] = None
        tax_allocation_available = False
        tax_allocation_note: Optional[str] = "Item-level tax allocation unavailable"
        clear_items_on_mismatch = False

        if invoice is not None:
            linked_returns = self._fetch_linked_returns(
                tenant_id=tenant_id,
                invoice_id=invoice.id,
                refund=refund,
                credit_note=credit_note,
            )
            if linked_returns:
                ret_tax_sum = sum(
                    (Decimal(str(r.tax_amount or 0)).quantize(Decimal("0.01")) for r in linked_returns),
                    Decimal("0.00"),
                )
                ret_tot_sum = sum(
                    (Decimal(str(r.total_amount or 0)).quantize(Decimal("0.01")) for r in linked_returns),
                    Decimal("0.00"),
                )
                if abs(ret_tot_sum - refund_dec) > Decimal("0.05"):
                    clear_items_on_mismatch = True
                    tax_allocation_available = False
                    tax_allocation_note = (
                        f"Item-level tax allocation unavailable "
                        f"(returned items total {ret_tot_sum:.2f} differs from refund {refund_dec:.2f})"
                    )
                else:
                    item_gst = self._credit_note_gst_from_returns(invoice, linked_returns)
                    stored_cgst = Decimal(str(credit_note.cgst_amount or 0)).quantize(Decimal("0.01"))
                    stored_sgst = Decimal(str(credit_note.sgst_amount or 0)).quantize(Decimal("0.01"))
                    stored_igst = Decimal(str(credit_note.igst_amount or 0)).quantize(Decimal("0.01"))
                    stored_tax_sum = (stored_cgst + stored_sgst + stored_igst).quantize(Decimal("0.01"))
                    if item_gst is not None:
                        calc_c = item_gst["cgst_amount"]
                        calc_s = item_gst["sgst_amount"]
                        calc_i = item_gst["igst_amount"]
                        calc_tax_sum = (calc_c + calc_s + calc_i).quantize(Decimal("0.01"))
                        reconciles_with_returns = abs(calc_tax_sum - ret_tax_sum) <= Decimal("0.01")
                        reconciles_with_stored = (
                            abs(stored_tax_sum - ret_tax_sum) <= Decimal("0.01")
                            and abs(stored_tax_sum - calc_tax_sum) <= Decimal("0.01")
                            and abs(stored_cgst - calc_c) <= Decimal("0.01")
                            and abs(stored_sgst - calc_s) <= Decimal("0.01")
                            and abs(stored_igst - calc_i) <= Decimal("0.01")
                        )
                        if (
                            reconciles_with_returns
                            and reconciles_with_stored
                            and Decimal("0.00") <= calc_tax_sum <= refund_dec
                            and not tax_marker_unavailable
                        ):
                            cn_cgst, cn_sgst, cn_igst = stored_cgst, stored_sgst, stored_igst
                            tax_allocation_available = True
                            tax_allocation_note = None
            elif (
                invoice.total_amount is not None
                and abs(refund_dec - Decimal(str(invoice.total_amount)).quantize(Decimal("0.01"))) <= Decimal("0.05")
                and not tax_marker_unavailable
            ):
                inv_c = Decimal(str(invoice.cgst_amount or 0)).quantize(Decimal("0.01"))
                inv_s = Decimal(str(invoice.sgst_amount or 0)).quantize(Decimal("0.01"))
                inv_i = Decimal(str(invoice.igst_amount or 0)).quantize(Decimal("0.01"))
                inv_tax_sum = inv_c + inv_s + inv_i
                inv_hdr_tax = Decimal(str(invoice.tax_amount or 0)).quantize(Decimal("0.01"))
                if inv_tax_sum <= refund_dec and (
                    invoice.tax_amount is None or abs(inv_tax_sum - inv_hdr_tax) <= Decimal("0.01")
                ):
                    cn_cgst, cn_sgst, cn_igst = inv_c, inv_s, inv_i
                    tax_allocation_available = True
                    tax_allocation_note = None
            else:
                tax_allocation_note = "Item-level tax allocation unavailable (standalone monetary refund)"

        return (
            tax_allocation_available,
            tax_allocation_note,
            cn_cgst,
            cn_sgst,
            cn_igst,
            clear_items_on_mismatch,
        )

    def generate_credit_note_pdf(
        self,
        tenant_id: int,
        credit_note_id: int,
        user: Optional[User] = None,
    ) -> bytes:
        from app.models.audit_log import AuditLog
        from app.models.credit_note import CreditNote
        from app.services.document_settings_service import DocumentSettingsService
        from app.services.document_renderer_service import DocumentRenderer

        credit_note = (
            self.db.query(CreditNote)
            .filter(CreditNote.id == credit_note_id, CreditNote.tenant_id == tenant_id)
            .first()
        )
        if not credit_note:
            raise NotFoundException("Credit note not found")

        invoice = self.get_invoice(tenant_id, credit_note.invoice_id, user=user)
        order = (
            self.db.query(Order)
            .filter(Order.id == invoice.order_id, Order.tenant_id == tenant_id)
            .first()
            if invoice and invoice.order_id
            else None
        )
        store_id = (
            (getattr(invoice, "store_id", None) if invoice else None)
            or (order.store_id if order and order.store_id else None)
        )
        store = (
            self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            if store_id
            else None
        )
        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        customer_id = (
            credit_note.customer_id
            or (getattr(invoice, "customer_id", None) if invoice else None)
            or (order.customer_id if order else None)
        )
        customer = (
            self.db.query(Customer)
            .filter(Customer.id == customer_id, Customer.tenant_id == tenant_id)
            .first()
            if customer_id
            else None
        )

        refund = (
            self.db.query(Refund)
            .filter(Refund.id == credit_note.refund_id, Refund.tenant_id == tenant_id)
            .first()
            if credit_note.refund_id
            else None
        )

        authorized_by: Optional[str] = None
        approved_at: Optional[datetime] = None
        if refund and str(refund.status or "").lower() == RefundStatus.APPROVED.value and refund.approved_by:
            approver = (
                self.db.query(User)
                .filter(User.id == refund.approved_by, User.tenant_id == tenant_id)
                .first()
            )
            if approver:
                authorized_by = approver.full_name or approver.email
            audit_entry = (
                self.db.query(AuditLog)
                .filter(
                    AuditLog.tenant_id == tenant_id,
                    AuditLog.action == "refund_approved",
                    AuditLog.entity_type == "refund",
                    AuditLog.entity_id == str(refund.id),
                )
                .order_by(AuditLog.id.desc())
                .first()
            )
            if audit_entry is not None:
                approved_at = audit_entry.created_at

        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        if not branding.business_name and tenant and tenant.name:
            branding.business_name = tenant.name
        branch_name = (store.name if store and store.name else "") or (getattr(branding, "branch_name", "") or "")
        store_address = (
            (store.address.strip() if store and store.address else "")
            or (branding.address.strip() if branding and branding.address else "")
        )

        tax_marker_unavailable, user_cn_notes = self._extract_credit_note_notes_parts(
            getattr(credit_note, "notes", None)
        )
        cn_reason = (
            (refund.reason if refund and refund.reason else None)
            or user_cn_notes
            or ""
        )
        cn_items = self._resolve_refund_items(
            tenant_id,
            refund=refund,
            invoice=invoice,
            order=order,
            credit_note=credit_note,
        )

        (
            tax_allocation_available,
            tax_allocation_note,
            cn_cgst,
            cn_sgst,
            cn_igst,
            clear_items_on_mismatch,
        ) = self._resolve_credit_note_gst_display(
            tenant_id=tenant_id,
            credit_note=credit_note,
            invoice=invoice,
            refund=refund,
            tax_marker_unavailable=tax_marker_unavailable,
        )
        if clear_items_on_mismatch:
            cn_items = []
        from app.utils.pdf_generator import _build_qr_payload
        cn_qr_data = (
            _build_qr_payload(
                invoice,
                store,
                customer,
                seller_gstin=(branding.gstin if branding.show_gstin else ""),
            )
            if (invoice and branding.show_qr)
            else None
        )

        cn_status = str(getattr(credit_note, "status", None) or "ISSUED").upper()
        cn_balance = (
            float(credit_note.balance_amount)
            if getattr(credit_note, "balance_amount", None) is not None
            else float(credit_note.refund_amount)
        )

        data = {
            "credit_note_no": credit_note.credit_note_no,
            "document_type": getattr(credit_note, "document_type", None) or "gst_credit_note",
            "is_redeemable": bool(getattr(credit_note, "is_redeemable", False)),
            "refund_id": refund.id if refund else None,
            "refund_number": f"REF-{refund.id}" if refund else None,
            "refund_method": refund.refund_method if refund else None,
            "refund_status": getattr(refund, "refund_status", None) if refund else None,
            "refund_reference": getattr(refund, "refund_reference", None) if refund else None,
            "authorized_by": authorized_by,
            "approved_at": approved_at,
            "valid_until": credit_note.valid_until,
            "branch_name": branch_name,
            "store_address": store_address,
            "invoice_number": invoice.invoice_number if invoice else "",
            "created_at": credit_note.created_at,
            "status": cn_status,
            "balance_amount": cn_balance,
            "refund_amount": float(credit_note.refund_amount),
            "tax_allocation_available": tax_allocation_available,
            "tax_allocation_note": tax_allocation_note,
            "cgst_amount": float(cn_cgst) if cn_cgst is not None else None,
            "sgst_amount": float(cn_sgst) if cn_sgst is not None else None,
            "igst_amount": float(cn_igst) if cn_igst is not None else None,
            "reason": cn_reason,
            "notes": user_cn_notes,
            "items": cn_items,
            "qr_data": cn_qr_data,
            "customer": {
                "name": customer.name,
                "phone": customer.phone or "",
                "address": customer.address or "",
                "gstin": customer.gstin or "",
            } if customer else None,
        }

        renderer = DocumentRenderer()
        return renderer.render("credit_note", data, branding)

    def _upload_to_s3(
        self,
        invoice: Invoice,
        pdf_bytes: bytes,
    ) -> str:
        s3 = boto3.client(
            "s3",
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
            region_name=settings.AWS_REGION,
        )

        key = (
            f"invoices/"
            f"{invoice.tenant_id}/"
            f"{invoice.invoice_number}.pdf"
        )

        s3.put_object(
            Bucket=settings.AWS_S3_BUCKET,
            Key=key,
            Body=pdf_bytes,
            ContentType="application/pdf",
        )

        url = (
            f"https://{settings.AWS_S3_BUCKET}.s3."
            f"{settings.AWS_REGION}.amazonaws.com/{key}"
        )

        invoice.pdf_url = url
        self.db.commit()

        return url

    def process_return(
        self,
        tenant_id: int,
        invoice_id: int,
        product_id: int,
        return_quantity: Decimal,
        reason: str | None = None,
        user: Optional[User] = None,
        condition: str = "sellable",
        idempotency_key: str | None = None,
        issue_credit_note: bool = False,
        refund_method: str = "cash",
        customer_consent: bool = False,
        shift_id: Optional[int] = None,
    ) -> dict:
        self.get_invoice(
            tenant_id,
            invoice_id,
            user=user,
        )

        if not isinstance(return_quantity, Decimal):
            return_quantity = Decimal(str(return_quantity))

        if return_quantity <= Decimal("0"):
            raise AppException("Return quantity must be greater than zero")

        cond = condition.strip().lower() if condition else ""
        if cond not in ("sellable", "damaged", "expired"):
            raise AppException(
                "Condition must be one of: sellable, damaged, expired"
            )

        if idempotency_key is not None:
            idempotency_key = idempotency_key.strip()
            if (
                not idempotency_key
                or any(character.isspace() for character in idempotency_key)
            ):
                raise AppException(
                    "Idempotency key must be a non-empty token without spaces"
                )

        refund_method = refund_method.strip().lower()
        if refund_method not in {"cash", "upi", "store_credit"}:
            raise AppException(
                "Refund method must be one of: cash, upi, store_credit"
            )

        if idempotency_key:
            existing_return = (
                self.db.query(InvoiceItemReturn)
                .filter(
                    InvoiceItemReturn.tenant_id == tenant_id,
                    InvoiceItemReturn.idempotency_key == idempotency_key,
                )
                .first()
            )
            if existing_return:
                if (
                    existing_return.invoice_id != invoice_id
                    or existing_return.product_id != product_id
                    or existing_return.quantity != return_quantity
                    or existing_return.condition != cond
                    or bool(existing_return.refund_id) != issue_credit_note
                ):
                    raise AppException("Idempotency key collision: request payload does not match existing return")

                inv_item = (
                    self.db.query(InvoiceItem)
                    .filter(InvoiceItem.id == existing_return.invoice_item_id)
                    .first()
                )
                cn = (
                    self.db.query(CreditNote)
                    .filter(CreditNote.id == existing_return.credit_note_id)
                    .first()
                    if existing_return.credit_note_id
                    else None
                )
                existing_refund = (
                    self.db.query(Refund)
                    .filter(Refund.id == existing_return.refund_id)
                    .first()
                    if existing_return.refund_id
                    else None
                )
                if (
                    existing_refund
                    and existing_refund.refund_method != refund_method
                ):
                    raise AppException(
                        "Idempotency key collision: request payload does not match existing return"
                    )
                return {
                    "return_id": existing_return.id,
                    "invoice_id": existing_return.invoice_id,
                    "product_id": existing_return.product_id,
                    "return_quantity": existing_return.quantity,
                    "condition": existing_return.condition,
                    "returned_quantity_total": inv_item.returned_quantity if inv_item else existing_return.quantity,
                    "remaining_returnable_quantity": (inv_item.quantity - inv_item.returned_quantity) if inv_item else Decimal("0"),
                    "reason": existing_return.reason,
                    "status": "return_processed",
                    "credit_note_id": cn.id if cn else None,
                    "credit_note_no": cn.credit_note_no if cn else None,
                    "gst_credit_note_no": cn.credit_note_no if cn else None,
                    "refund_id": existing_return.refund_id,
                    "refund_method": (
                        existing_refund.refund_method if existing_refund else None
                    ),
                    "refund_status": (
                        getattr(existing_refund, "refund_status", None) if existing_refund else None
                    ),
                    "issue_credit_note": bool(cn or existing_refund),
                }

        _return_mutex.acquire()
        try:
            order, invoice = self._lock_order_then_invoice(tenant_id, invoice_id)

            invoice_item = (
                self.db.query(InvoiceItem)
                .filter(
                    InvoiceItem.invoice_id == invoice.id,
                    InvoiceItem.product_id == product_id,
                )
                .with_for_update()
                .first()
            )
            if not invoice_item:
                raise NotFoundException("Product not found on invoice")

            ret_prod = (
                self.db.query(Product)
                .filter(Product.id == product_id, Product.tenant_id == tenant_id)
                .first()
            )
            try:
                return_quantity = validate_quantity_for_uom(
                    return_quantity,
                    unit=getattr(ret_prod, "unit", "pcs") if ret_prod else "pcs",
                    field_name="Return quantity",
                    allow_zero=False,
                    max_decimal_places=3,
                    max_value=Decimal("10000"),
                )
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc

            current_returned = getattr(invoice_item, "returned_quantity", None) or Decimal("0.00")
            remaining_returnable = invoice_item.quantity - current_returned

            if return_quantity > remaining_returnable:
                raise AppException(
                    f"Return quantity ({return_quantity}) exceeds remaining returnable quantity ({remaining_returnable})"
                )

            order_item = None
            if order:
                order_item = (
                    self.db.query(OrderItem)
                    .filter(
                        OrderItem.order_id == order.id,
                        OrderItem.product_id == product_id,
                    )
                    .with_for_update()
                    .first()
                )

            store_id = invoice.store_id or (order.store_id if order else None)
            if not store_id:
                raise AppException("Invoice has no associated store")

            invoice_item.returned_quantity = current_returned + return_quantity

            from app.schemas.inventory import StockInRequest

            batch_allocations = []
            if order_item:
                batch_allocations = (
                    self.db.query(OrderItemBatchAllocation)
                    .filter(OrderItemBatchAllocation.order_item_id == order_item.id)
                    .order_by(OrderItemBatchAllocation.id.asc())
                    .with_for_update()
                    .all()
                )

            restored_batches = []
            if batch_allocations:
                restored_batches = BatchAllocationService(self.db, user=user).restore_batch_allocation(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    order_item_id=order_item.id,
                    quantity_to_restore=return_quantity,
                    condition=cond,
                    reference_id=invoice.id,
                    reference_type="INVOICE_RETURN",
                    notes=reason or f"Return for invoice {invoice.invoice_number}",
                    commit=False,
                )
            else:
                product = (
                    self.db.query(Product)
                    .filter(
                        Product.id == product_id,
                        Product.tenant_id == tenant_id,
                    )
                    .first()
                )
                is_batch_tracked = product and getattr(product, "track_batch", False)

                if cond == "sellable":
                    if is_batch_tracked:
                        raise ConflictException(
                            f"Cannot safely restore stock for batch-tracked product #{product_id} "
                            f"on invoice #{invoice.invoice_number} without batch allocation records."
                        )
                    InventoryService(self.db).stock_in(
                        tenant_id,
                        StockInRequest(
                            store_id=store_id,
                            product_id=product_id,
                            quantity=return_quantity,
                            notes=reason or f"Return for invoice {invoice.invoice_number}",
                        ),
                        commit=False,
                        movement_type=StockMovementType.RETURN.value,
                        reference_id=invoice.id,
                        reference_type="INVOICE_RETURN",
                        created_by=getattr(user, "id", None) if user else None,
                    )
                else:
                    inv = InventoryService(self.db)._get_or_create_inventory(tenant_id, store_id, product_id)
                    movement = StockMovement(
                        tenant_id=tenant_id,
                        store_id=store_id,
                        product_id=product_id,
                        movement_type=StockMovementType.ADJUSTMENT.value,
                        quantity=Decimal("0.0000"),
                        previous_stock=inv.quantity,
                        new_stock=inv.quantity,
                        reference_id=invoice.id,
                        reference_type="RETURN_DAMAGED",
                        notes=reason or f"Return of {cond} goods for invoice {invoice.invoice_number} - zero saleable stock added",
                        created_by=getattr(user, "id", None) if user else None,
                    )
                    self.db.add(movement)

            item_ratio = return_quantity / invoice_item.quantity if invoice_item.quantity > Decimal("0") else Decimal("0")
            line_unit_price = invoice_item.unit_price
            item_comp_sum = (
                Decimal(str(getattr(invoice_item, "cgst_amount", None) or 0))
                + Decimal(str(getattr(invoice_item, "sgst_amount", None) or 0))
                + Decimal(str(getattr(invoice_item, "igst_amount", None) or 0))
            )
            if item_comp_sum > Decimal("0") and item_comp_sum == Decimal(str(invoice_item.gst_amount or 0)):
                r_cgst = (Decimal(str(invoice_item.cgst_amount or 0)) * item_ratio).quantize(Decimal("0.01"))
                r_sgst = (Decimal(str(invoice_item.sgst_amount or 0)) * item_ratio).quantize(Decimal("0.01"))
                r_igst = (Decimal(str(invoice_item.igst_amount or 0)) * item_ratio).quantize(Decimal("0.01"))
                line_tax = r_cgst + r_sgst + r_igst
            else:
                line_tax = (invoice_item.gst_amount * item_ratio).quantize(Decimal("0.01"))
            line_total = (invoice_item.total_amount * item_ratio).quantize(Decimal("0.01"))
            items_gross_sum = sum(
                (Decimal(str(getattr(it, "total_amount", None) or 0)) for it in (invoice.items or [])),
                Decimal("0.00"),
            ).quantize(Decimal("0.01"))
            inv_net_total = Decimal(str(getattr(invoice, "total_amount", None) or 0)).quantize(Decimal("0.01"))
            if items_gross_sum > inv_net_total + Decimal("0.01") and inv_net_total >= Decimal("0.00"):
                disc_scale = inv_net_total / items_gross_sum
                line_total = (line_total * disc_scale).quantize(Decimal("0.01"))
                line_tax = (line_tax * disc_scale).quantize(Decimal("0.01"))

            canonical_return = InvoiceItemReturn(
                tenant_id=tenant_id,
                store_id=store_id,
                invoice_id=invoice.id,
                invoice_item_id=invoice_item.id,
                order_item_id=order_item.id if order_item else None,
                product_id=product_id,
                batch_id=int(restored_batches[0]["batch_id"]) if restored_batches else None,
                quantity=return_quantity,
                unit_price=line_unit_price,
                tax_amount=line_tax,
                total_amount=line_total,
                condition=cond,
                reason=reason,
                idempotency_key=idempotency_key,
                user_id=getattr(user, "id", None) if user else None,
            )
            self.db.add(canonical_return)
            self.db.flush()

            total_invoiced = sum((i.quantity for i in invoice.items), Decimal("0"))
            total_returned = sum(((getattr(i, "returned_quantity", None) or Decimal("0")) for i in invoice.items), Decimal("0"))
            if total_returned >= total_invoiced:
                if order:
                    order.status = OrderStatus.RETURNED.value
                if not issue_credit_note:
                    invoice.status = "refunded"

            created_credit_note = None
            created_refund = None
            if issue_credit_note:
                created_refund = self.create_refund(
                    tenant_id=tenant_id,
                    invoice_id=invoice.id,
                    refund_amount=line_total,
                    refund_method=refund_method or "cash",
                    reason=reason or f"Return for item {product_id}",
                    user=user,
                    customer_consent=customer_consent,
                    shift_id=shift_id,
                    commit=False,
                )
                created_credit_note = self._approve_refund_internal(
                    tenant_id=tenant_id,
                    refund=created_refund,
                    approved_by_user_id=getattr(user, "id", 1) if user else 1,
                    user=user,
                    return_id=canonical_return.id,
                    commit=False,
                )
                canonical_return.refund_id = created_refund.id
                canonical_return.credit_note_id = created_credit_note.id if created_credit_note is not None else None

            self.db.commit()

            try:
                from app.services.sms_service import SMSService

                order = getattr(invoice, "order", None)
                order_id = order.id if order else getattr(invoice, "order_id", None)
                order_number = order.order_number if order else invoice.invoice_number
                customer_id = order.customer_id if order else getattr(invoice, "customer_id", None)
                SMSService(self.db).send_return_status_sms(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    customer_id=customer_id,
                    order_id=order_id,
                    order_number=order_number,
                    return_number=f"RET-{canonical_return.id}",
                    status_label="return_processed",
                    refund_amount=line_total,
                    reason=reason,
                )
            except Exception as sms_exc:
                logger.warning("Could not queue return SMS for return %s: %s", canonical_return.id, sms_exc)

            return {
                "return_id": canonical_return.id,
                "store_id": store_id,
                "invoice_id": invoice_id,
                "product_id": product_id,
                "return_quantity": return_quantity,
                "condition": cond,
                "returned_quantity_total": invoice_item.returned_quantity,
                "remaining_returnable_quantity": invoice_item.quantity - invoice_item.returned_quantity,
                "reason": reason,
                "status": "return_processed",
                "restored_batches": restored_batches,
                "credit_note_id": created_credit_note.id if created_credit_note else None,
                "credit_note_no": created_credit_note.credit_note_no if created_credit_note else None,
                "gst_credit_note_no": created_credit_note.credit_note_no if created_credit_note else None,
                "refund_id": created_refund.id if created_refund else None,
                "refund_method": (
                    created_refund.refund_method if created_refund else None
                ),
                "refund_status": (
                    getattr(created_refund, "refund_status", None) if created_refund else None
                ),
                "issue_credit_note": bool(created_credit_note),
            }
        except Exception:
            self.db.rollback()
            raise
        finally:
            _return_mutex.release()

    def _eligible_paid_amount(self, invoice: Invoice) -> Decimal:
        """Compute total eligible refundable amount from completed payments (legacy fallback to total_amount if paid without rows)."""
        completed_payments = (
            self.db.query(func.coalesce(func.sum(Payment.amount), 0))
            .filter(
                Payment.invoice_id == invoice.id,
                Payment.tenant_id == invoice.tenant_id,
                Payment.status.in_([PaymentStatus.COMPLETED.value, "success", "paid"]),
            )
            .with_for_update()
            .scalar()
        )
        paid_amount = Decimal(str(completed_payments or 0)).quantize(Decimal("0.01"))
        inv_total = Decimal(str(invoice.total_amount or 0)).quantize(Decimal("0.01"))
        if paid_amount <= Decimal("0.00") and (invoice.status or "").strip().lower() == "paid":
            return inv_total
        if paid_amount > Decimal("0.00"):
            return min(paid_amount, inv_total)
        return inv_total

    def _sync_invoice_refunded_status(
        self,
        invoice: Invoice,
        order: Optional[Order] = None,
    ) -> None:
        """Mark invoice/order refunded only once settled approved refunds cover invoice total."""
        settled_total = Decimal(
            str(
                self.db.query(func.coalesce(func.sum(Refund.refund_amount), 0))
                .filter(
                    Refund.invoice_id == invoice.id,
                    Refund.tenant_id == invoice.tenant_id,
                    Refund.status == RefundStatus.APPROVED.value,
                    func.coalesce(Refund.refund_status, RefundSettlementStatus.COMPLETED.value)
                    == RefundSettlementStatus.COMPLETED.value,
                )
                .scalar()
                or 0
            )
        ).quantize(Decimal("0.01"))
        inv_total = Decimal(str(invoice.total_amount or 0)).quantize(Decimal("0.01"))
        if inv_total > Decimal("0.00") and settled_total + Decimal("0.01") >= inv_total:
            invoice.status = "refunded"
            target_order = order
            if target_order is None and invoice.order_id:
                target_order = (
                    self.db.query(Order)
                    .filter(Order.id == invoice.order_id, Order.tenant_id == invoice.tenant_id)
                    .with_for_update()
                    .first()
                )
            if target_order is not None:
                target_order.status = OrderStatus.REFUNDED.value

    def _lock_order_then_invoice(self, tenant_id: int, invoice_id: int) -> tuple[Optional[Order], Invoice]:
        """Acquire database row locks strictly in Order -> Invoice order."""
        ord_id = (
            self.db.query(Invoice.order_id)
            .filter(Invoice.id == invoice_id, Invoice.tenant_id == tenant_id)
            .scalar()
        )
        order = None
        if ord_id is not None:
            order = (
                self.db.query(Order)
                .populate_existing()
                .filter(Order.id == ord_id, Order.tenant_id == tenant_id)
                .with_for_update()
                .first()
            )
        invoice = (
            self.db.query(Invoice)
            .populate_existing()
            .filter(Invoice.id == invoice_id, Invoice.tenant_id == tenant_id)
            .with_for_update()
            .first()
        )
        if not invoice:
            raise NotFoundException("Invoice not found")
        return order, invoice

    def _lock_invoice_and_refund(self, tenant_id: int, refund_id: int) -> tuple[Invoice, Refund]:
        """Acquire database row locks strictly in Order -> Invoice -> Refund order to prevent AB-BA deadlocks."""
        inv_id = (
            self.db.query(Refund.invoice_id)
            .filter(Refund.id == refund_id, Refund.tenant_id == tenant_id)
            .scalar()
        )
        if inv_id is None:
            raise NotFoundException("Refund not found")
        _, invoice = self._lock_order_then_invoice(tenant_id, inv_id)
        refund = (
            self.db.query(Refund)
            .populate_existing()
            .filter(Refund.id == refund_id, Refund.tenant_id == tenant_id)
            .with_for_update()
            .first()
        )
        if not refund:
            raise NotFoundException("Refund not found")
        return invoice, refund

    def create_refund(
        self,
        tenant_id: int,
        invoice_id: int,
        refund_amount: Decimal,
        refund_method: str,
        reason: str | None,
        user: Optional[User] = None,
        idempotency_key: Optional[str] = None,
        commit: bool = True,
        approved_by: Optional[int] = None,
        customer_consent: bool = False,
        shift_id: Optional[int] = None,
        transaction_id: Optional[int] = None,
    ) -> Refund:
        from sqlalchemy.exc import IntegrityError
        from app.services.refund_policy_service import RefundPolicyService

        self.get_invoice(
            tenant_id,
            invoice_id,
            user=user,
        )

        if not isinstance(refund_amount, Decimal):
            refund_amount = Decimal(str(refund_amount))
        refund_amount = refund_amount.quantize(Decimal("0.01"))

        if refund_amount <= 0:
            raise AppException(
                "Refund amount must be greater than zero"
            )

        if idempotency_key:
            idempotency_key = idempotency_key.strip()

        _refund_mutex.acquire()
        try:
            order, invoice = self._lock_order_then_invoice(tenant_id, invoice_id)

            if idempotency_key:
                existing_idemp = (
                    self.db.query(Refund)
                    .filter(
                        Refund.tenant_id == tenant_id,
                        Refund.idempotency_key == idempotency_key,
                    )
                    .with_for_update()
                    .first()
                )
                if existing_idemp:
                    if (
                        existing_idemp.invoice_id != invoice_id
                        or Decimal(str(existing_idemp.refund_amount)).quantize(Decimal("0.01")) != refund_amount
                        or (existing_idemp.refund_method or "").strip().lower() != (refund_method or "").strip().lower()
                    ):
                        raise AppException("Idempotency key collision: refund request payload does not match existing refund")
                    return existing_idemp

            method_norm = (refund_method or "").strip().lower()
            if method_norm not in ("cash", "upi", "store_credit"):
                raise AppException("Refund method must be one of: cash, upi, store_credit", status_code=422)
            refund_method = method_norm

            customer_id = (order.customer_id if order else None) or getattr(invoice, "customer_id", None)

            policy = RefundPolicyService(self.db).validate_refund_against_policy(
                tenant_id,
                invoice=invoice,
                order=order,
                refund_method=method_norm,
                refund_amount=refund_amount,
                customer_id=customer_id,
                customer_consent=bool(customer_consent),
                user=user,
            )

            if transaction_id is not None:
                linked_pmt = (
                    self.db.query(Payment)
                    .filter(
                        Payment.id == transaction_id,
                        Payment.tenant_id == tenant_id,
                        or_(
                            Payment.invoice_id == invoice_id,
                            Payment.order_id == invoice.order_id,
                        )
                        if invoice.order_id is not None
                        else (Payment.invoice_id == invoice_id),
                    )
                    .with_for_update()
                    .first()
                )
                if not linked_pmt:
                    raise NotFoundException("Original payment transaction not found for this invoice")
                if (linked_pmt.status or "").strip().lower() not in ("completed", "success", "paid"):
                    raise AppException("Cannot refund an uncompleted payment transaction", status_code=422)
                pmt_prior = Decimal(
                    str(
                        self.db.query(func.coalesce(func.sum(Refund.refund_amount), 0))
                        .filter(
                            Refund.tenant_id == tenant_id,
                            Refund.transaction_id == transaction_id,
                            or_(
                                Refund.status == RefundStatus.PENDING.value,
                                and_(
                                    Refund.status == RefundStatus.APPROVED.value,
                                    func.coalesce(Refund.refund_status, RefundSettlementStatus.COMPLETED.value)
                                    != RefundSettlementStatus.FAILED.value,
                                ),
                            ),
                        )
                        .with_for_update()
                        .scalar()
                        or 0
                    )
                )
                if pmt_prior + refund_amount > Decimal(str(linked_pmt.amount)):
                    raise AppException(
                        f"Refund amount exceeds remaining refundable balance on payment #{transaction_id}",
                        status_code=422,
                    )

            eligible_paid_amount = self._eligible_paid_amount(invoice)

            existing_refunds = (
                self.db.query(
                    func.coalesce(
                        func.sum(Refund.refund_amount),
                        0,
                    )
                )
                .filter(
                    Refund.invoice_id == invoice_id,
                    Refund.tenant_id == tenant_id,
                    or_(
                        Refund.status == RefundStatus.PENDING.value,
                        and_(
                            Refund.status == RefundStatus.APPROVED.value,
                            func.coalesce(Refund.refund_status, RefundSettlementStatus.COMPLETED.value)
                            != RefundSettlementStatus.FAILED.value,
                        ),
                    ),
                )
                .with_for_update()
                .scalar()
            )
            total_active = Decimal(str(existing_refunds or 0))

            if total_active + refund_amount > eligible_paid_amount:
                raise AppException(
                    f"Cumulative refund amount ({total_active + refund_amount}) cannot exceed eligible paid amount ({eligible_paid_amount})"
                )

            resolved_shift_id: Optional[int] = None
            if method_norm == "cash":
                resolved_shift_id = self._resolve_pos_shift_id(
                    tenant_id=tenant_id,
                    store_id=invoice.store_id or (order.store_id if order else None),
                    requested_shift_id=shift_id,
                    user=user,
                )

            approver_user_id = approved_by
            if approver_user_id is not None:
                approver = (
                    self.db.query(User)
                    .filter(
                        User.id == approver_user_id,
                        User.tenant_id == tenant_id,
                    )
                    .first()
                )
                if not approver:
                    raise AppException(
                        f"Approver user {approver_user_id} not found in this tenant"
                    )

            refund = Refund(
                tenant_id=tenant_id,
                invoice_id=invoice_id,
                transaction_id=transaction_id,
                shift_id=resolved_shift_id,
                refund_amount=refund_amount,
                refund_method=refund_method,
                status=RefundStatus.PENDING.value,
                refund_status=RefundSettlementStatus.AWAITING_APPROVAL.value,
                reason=reason,
                idempotency_key=idempotency_key,
                refund_reference=None,
                customer_consent=bool(customer_consent),
                approved_by=approver_user_id,
            )

            try:
                if idempotency_key:
                    with self.db.begin_nested():
                        self.db.add(refund)
                        self.db.flush()
                else:
                    self.db.add(refund)
                    self.db.flush()
            except IntegrityError as exc:
                if idempotency_key:
                    existing_concurrent = (
                        self.db.query(Refund)
                        .filter(
                            Refund.tenant_id == tenant_id,
                            Refund.idempotency_key == idempotency_key,
                        )
                        .first()
                    )
                    if existing_concurrent:
                        if (
                            existing_concurrent.invoice_id != invoice_id
                            or Decimal(str(existing_concurrent.refund_amount)).quantize(Decimal("0.01")) != refund_amount
                            or (existing_concurrent.refund_method or "").strip().lower() != method_norm
                        ):
                            raise AppException("Idempotency key collision: refund request payload does not match existing refund") from exc
                        return existing_concurrent
                raise

            auto_threshold = policy.get("auto_approve_below_amount")
            should_auto_approve = bool(
                commit
                and approver_user_id is None
                and user is not None
                and (
                    not policy.get("require_approval", True)
                    or (auto_threshold is not None and refund_amount <= Decimal(str(auto_threshold)))
                )
            )
            if should_auto_approve:
                self._approve_refund_internal(
                    tenant_id=tenant_id,
                    refund=refund,
                    approved_by_user_id=user.id,
                    user=user,
                    commit=True,
                )
                self.db.refresh(refund)
            elif commit:
                self.db.commit()
                self.db.refresh(refund)
                try:
                    from app.services.notification_events import emit_refund_event
                    emit_refund_event(
                        self.db,
                        refund=refund,
                        invoice=invoice,
                        event_type="requested",
                        actor_user_id=user.id if user else None,
                    )
                except Exception:
                    pass
            else:
                self.db.flush()

            return refund
        except Exception:
            if commit:
                self.db.rollback()
            raise
        finally:
            _refund_mutex.release()

    def approve_refund(
        self,
        tenant_id: int,
        refund_id: int,
        approved_by_user_id: int,
        user: Optional[User] = None,
    ) -> Refund:
        _, refund = self._lock_invoice_and_refund(tenant_id, refund_id)

        self._approve_refund_internal(
            tenant_id=tenant_id,
            refund=refund,
            approved_by_user_id=approved_by_user_id,
            user=user,
            commit=True,
        )
        self.db.refresh(refund)
        return refund

    def _approve_refund_internal(
        self,
        tenant_id: int,
        refund: Refund,
        approved_by_user_id: int,
        user: Optional[User] = None,
        return_id: Optional[int] = None,
        commit: bool = True,
        credit_wallet: bool = True,
        store_credit_valid_days: Optional[int] = None,
    ) -> Optional[CreditNote]:
        from datetime import timedelta
        from app.services.customer_service import CustomerService
        from app.services.refund_policy_service import RefundPolicyService

        if refund.status != RefundStatus.PENDING.value:
            raise AppException(
                "Only pending refunds can be approved"
            )

        method_norm = (refund.refund_method or "").strip().lower()
        if method_norm not in ("cash", "upi", "store_credit"):
            raise AppException("Refund method must be one of: cash, upi, store_credit", status_code=422)

        invoice = (
            self.db.query(Invoice)
            .filter(
                Invoice.id == refund.invoice_id,
                Invoice.tenant_id == tenant_id,
            )
            .with_for_update()
            .first()
        )
        if not invoice:
            raise NotFoundException("Invoice not found")

        self.get_invoice(
            tenant_id,
            refund.invoice_id,
            user=user,
        )

        eligible_paid_amount = self._eligible_paid_amount(invoice)
        prior_approved = (
            self.db.query(func.coalesce(func.sum(Refund.refund_amount), 0))
            .filter(
                Refund.invoice_id == refund.invoice_id,
                Refund.tenant_id == tenant_id,
                Refund.id != refund.id,
                Refund.status == RefundStatus.APPROVED.value,
                func.coalesce(Refund.refund_status, RefundSettlementStatus.COMPLETED.value)
                != RefundSettlementStatus.FAILED.value,
            )
            .scalar()
        )
        if Decimal(str(prior_approved or 0)) + refund.refund_amount > eligible_paid_amount:
            raise AppException("Approved refund exceeds eligible paid invoice total")

        order = (
            self.db.query(Order)
            .filter(Order.id == invoice.order_id, Order.tenant_id == tenant_id)
            .first()
            if invoice.order_id
            else None
        )
        customer_id = (order.customer_id if order else None) or getattr(invoice, "customer_id", None)

        if method_norm == "store_credit" and not customer_id:
            raise AppException(
                "Store Credit requires a registered customer; register walk-in customer before approval",
                status_code=422,
            )

        now_ts = datetime.utcnow()
        refund.status = RefundStatus.APPROVED.value
        refund.approved_by = approved_by_user_id

        if method_norm == "upi":
            if getattr(refund, "refund_status", None) in (None, RefundSettlementStatus.AWAITING_APPROVAL.value):
                refund.refund_status = RefundSettlementStatus.AWAITING_TRANSFER.value
        elif method_norm == "cash":
            refund.refund_status = RefundSettlementStatus.COMPLETED.value
            refund.settled_at = refund.settled_at or now_ts
            if getattr(refund, "shift_id", None) is None and user is not None:
                refund.shift_id = self._resolve_pos_shift_id(
                    tenant_id=tenant_id,
                    store_id=invoice.store_id or (order.store_id if order else None),
                    requested_shift_id=None,
                    user=user,
                )
        elif method_norm == "store_credit":
            policy = RefundPolicyService(self.db).get_policy(
                tenant_id,
                store_id=invoice.store_id or (order.store_id if order else None),
                user=None,
            )
            eff_days = store_credit_valid_days if store_credit_valid_days is not None else policy.get("store_credit_validity_days")
            expires_at = (now_ts + timedelta(days=int(eff_days))) if (eff_days and int(eff_days) > 0) else None
            if credit_wallet:
                CustomerService(self.db).apply_wallet_credit(
                    tenant_id=tenant_id,
                    customer_id=customer_id,
                    amount=Decimal(str(refund.refund_amount)).quantize(Decimal("0.01")),
                    reference_no=f"REF-{refund.id}",
                    remarks=refund.reason or f"Store credit refund for invoice {invoice.invoice_number}",
                    refund_id=refund.id,
                    invoice_id=invoice.id,
                    order_id=order.id if order else None,
                    expires_at=expires_at,
                    store_id=invoice.store_id,
                    user=user,
                    commit=False,
                )
            refund.refund_status = RefundSettlementStatus.COMPLETED.value
            refund.settled_at = refund.settled_at or now_ts

        self.db.flush()

        linked_returns = self._fetch_linked_returns(
            tenant_id=tenant_id,
            invoice_id=refund.invoice_id,
            refund=refund,
            return_id=return_id,
        )
        gst_allocation_status = "verified"
        gst_allocation_reason: Optional[str] = None
        if linked_returns:
            gst = self._credit_note_gst_from_returns(invoice, linked_returns)
            if gst is None:
                gst_allocation_status = "unavailable"
                gst_allocation_reason = (
                    "GST allocation unavailable: linked returned item tax components are missing, ambiguous, or inconsistent"
                )
                logger.warning(
                    "Credit note GST allocation unavailable on refund approval: tenant_id=%s refund_id=%s invoice_id=%s refund_amount=%s",
                    tenant_id,
                    refund.id,
                    refund.invoice_id,
                    refund.refund_amount,
                )
                gst = {
                    "cgst_amount": Decimal("0.00"),
                    "sgst_amount": Decimal("0.00"),
                    "igst_amount": Decimal("0.00"),
                }
        else:
            gst = self._credit_note_gst_breakdown(
                invoice,
                refund.refund_amount,
            )
            inv_total_q = Decimal(str(getattr(invoice, "total_amount", None) or 0)).quantize(Decimal("0.01"))
            refund_q = Decimal(str(refund.refund_amount or 0)).quantize(Decimal("0.01"))
            if inv_total_q <= Decimal("0.00") or abs(refund_q - inv_total_q) > Decimal("0.05"):
                gst_allocation_status = "unavailable"
                gst_allocation_reason = (
                    "GST allocation unavailable: standalone partial monetary refund without item-level allocation"
                )

        audit_payload: dict[str, Any] = {
            "invoice_id": refund.invoice_id,
            "refund_amount": str(refund.refund_amount),
            "refund_method": refund.refund_method,
            "refund_status": refund.refund_status,
            "tax_allocation_available": gst_allocation_status == "verified",
            "gst_allocation_status": gst_allocation_status,
        }
        if gst_allocation_reason is not None:
            audit_payload["gst_allocation_reason"] = gst_allocation_reason

        AuditService(self.db).log(
            tenant_id,
            approved_by_user_id,
            "refund_approved",
            "refund",
            refund.id,
            audit_payload,
            commit=commit,
        )

        # Statutory GST Credit Note applies when invoice had GST or seller is GST-registered;
        # non-GST/unregistered supplies issue a non-redeemable non_gst_credit_note memo.
        # Redeemable Store Credit is maintained solely in CustomerWallet.
        credit_note = (
            self.db.query(CreditNote)
            .filter(CreditNote.tenant_id == tenant_id, CreditNote.refund_id == refund.id)
            .first()
        )
        if credit_note is None:
            from app.services.document_settings_service import DocumentSettingsService
            seller_store = (
                self.db.query(Store)
                .filter(Store.id == invoice.store_id, Store.tenant_id == tenant_id)
                .first()
                if invoice.store_id
                else None
            )
            seller_tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
            branding_gstin = ""
            try:
                branding_gstin = (
                    DocumentSettingsService(self.db)
                    .resolve_branding(tenant_id=tenant_id, store_id=invoice.store_id)
                    .gstin
                    or ""
                ).strip()
            except Exception:
                branding_gstin = ""
            seller_gstin = (
                (seller_store.gstin.strip() if seller_store and getattr(seller_store, "gstin", None) else "")
                or branding_gstin
                or (seller_tenant.gstin.strip() if seller_tenant and getattr(seller_tenant, "gstin", None) else "")
            )
            inv_tax_amt = (
                Decimal(str(getattr(invoice, "tax_amount", None) or 0))
                + Decimal(str(getattr(invoice, "cgst_amount", None) or 0))
                + Decimal(str(getattr(invoice, "sgst_amount", None) or 0))
                + Decimal(str(getattr(invoice, "igst_amount", None) or 0))
            )
            cn_tax_amt = gst["cgst_amount"] + gst["sgst_amount"] + gst["igst_amount"]
            is_gst_applicable = bool(seller_gstin) or inv_tax_amt > Decimal("0.00") or cn_tax_amt > Decimal("0.00")
            doc_type = "gst_credit_note" if is_gst_applicable else "non_gst_credit_note"

            credit_note = CreditNote(
                tenant_id=tenant_id,
                credit_note_no=self._generate_credit_note_number(
                    tenant_id, store_id=invoice.store_id
                ),
                document_type=doc_type,
                is_redeemable=False,
                invoice_id=refund.invoice_id,
                refund_id=refund.id,
                refund_amount=refund.refund_amount,
                balance_amount=Decimal("0.00"),
                status="issued",
                customer_id=customer_id,
                valid_until=None,
                notes=gst_allocation_reason,
                cgst_amount=gst["cgst_amount"],
                sgst_amount=gst["sgst_amount"],
                igst_amount=gst["igst_amount"],
                return_id=return_id,
            )
            self.db.add(credit_note)
            self.db.flush()

        for ret_row in linked_returns:
            if ret_row.refund_id is None:
                ret_row.refund_id = refund.id
            if ret_row.credit_note_id is None:
                ret_row.credit_note_id = credit_note.id

        self._sync_invoice_refunded_status(invoice, order)

        if commit:
            self.db.commit()
            try:
                from app.services.notification_events import emit_refund_event
                order_for_notif = self.db.query(Order).filter(Order.id == invoice.order_id).first() if invoice.order_id else None
                cust_id = order_for_notif.customer_id if order_for_notif else getattr(invoice, "customer_id", None)
                emit_refund_event(
                    self.db,
                    refund=refund,
                    invoice=invoice,
                    event_type="approved",
                    customer_id=cust_id,
                    actor_user_id=approved_by_user_id,
                )
            except Exception:
                pass
            try:
                from app.services.sms_service import SMSService

                order = self.db.query(Order).filter(Order.id == invoice.order_id).first() if invoice.order_id else None
                customer_id = order.customer_id if order else getattr(invoice, "customer_id", None)
                order_number = order.order_number if order else invoice.invoice_number
                return_ref = credit_note.credit_note_no if credit_note is not None else f"REF-{refund.id}"
                SMSService(self.db).send_return_status_sms(
                    tenant_id=tenant_id,
                    store_id=invoice.store_id,
                    customer_id=customer_id,
                    order_id=order.id if order else None,
                    order_number=order_number,
                    return_number=return_ref,
                    status_label="refunded",
                    refund_amount=refund.refund_amount,
                )
            except Exception as sms_exc:
                ref_log = credit_note.credit_note_no if credit_note is not None else f"REF-{refund.id}"
                logger.warning("Could not queue refund SMS for %s: %s", ref_log, sms_exc)
        else:
            self.db.flush()

        return credit_note

    def confirm_refund_transfer(
        self,
        tenant_id: int,
        refund_id: int,
        utr_number: str,
        gateway_provider: Optional[str] = "manual_utr",
        settled_at: Optional[datetime] = None,
        notes: Optional[str] = None,
        user: Optional[User] = None,
    ) -> Refund:
        inv_locked, refund = self._lock_invoice_and_refund(tenant_id, refund_id)

        self.get_invoice(tenant_id, refund.invoice_id, user=user)
        if (refund.refund_method or "").strip().lower() != "upi":
            raise AppException("Transfer confirmation only applies to UPI/Bank refunds", status_code=422)
        if refund.status != RefundStatus.APPROVED.value:
            raise AppException("Refund must be approved before confirming transfer", status_code=422)

        utr_clean = (utr_number or "").strip()
        if not utr_clean:
            raise AppException("UTR / bank transfer reference is required", status_code=422)

        if refund.refund_status == RefundSettlementStatus.COMPLETED.value:
            if (refund.refund_reference or "").strip() == utr_clean:
                return refund
            raise ConflictException("UPI refund transfer has already been completed with a different reference")
        if refund.refund_status == RefundSettlementStatus.FAILED.value:
            raise ConflictException("Failed UPI transfer cannot be confirmed directly; call retry-transfer first")

        dup = (
            self.db.query(Refund)
            .filter(
                Refund.tenant_id == tenant_id,
                Refund.refund_reference == utr_clean,
                Refund.id != refund.id,
            )
            .first()
        )
        if dup is not None:
            raise ConflictException("This UTR / transfer reference is already linked to another refund")

        refund.refund_status = RefundSettlementStatus.COMPLETED.value
        refund.refund_reference = utr_clean
        refund.gateway_provider = (gateway_provider or refund.gateway_provider or "manual_utr").strip()
        refund.settled_at = settled_at or datetime.utcnow()
        refund.failure_reason = None
        if notes and notes.strip():
            clean_note = notes.strip()
            refund.reason = f"{refund.reason} [UTR Note: {clean_note}]".strip() if refund.reason else f"[UTR Note: {clean_note}]"

        self.db.flush()

        self._sync_invoice_refunded_status(inv_locked)

        AuditService(self.db).log(
            tenant_id,
            user.id if user else None,
            "refund_transfer_confirmed",
            "refund",
            refund.id,
            {
                "invoice_id": refund.invoice_id,
                "refund_amount": str(refund.refund_amount),
                "utr_number": utr_clean,
                "gateway_provider": refund.gateway_provider,
            },
            commit=False,
        )
        self.db.commit()
        self.db.refresh(refund)
        return refund

    def fail_refund_transfer(
        self,
        tenant_id: int,
        refund_id: int,
        failure_reason: str,
        user: Optional[User] = None,
    ) -> Refund:
        _, refund = self._lock_invoice_and_refund(tenant_id, refund_id)

        self.get_invoice(tenant_id, refund.invoice_id, user=user)
        if (refund.refund_method or "").strip().lower() != "upi":
            raise AppException("Transfer failure only applies to UPI/Bank refunds", status_code=422)
        if refund.status != RefundStatus.APPROVED.value:
            raise AppException("Only approved UPI refunds can be marked transfer failed", status_code=422)
        if refund.refund_status == RefundSettlementStatus.COMPLETED.value:
            raise ConflictException("Completed UPI refund cannot be marked as failed")

        clean_reason = (failure_reason or "").strip()
        if not clean_reason:
            raise AppException("Failure reason is required", status_code=422)

        refund.refund_status = RefundSettlementStatus.FAILED.value
        refund.failure_reason = clean_reason

        AuditService(self.db).log(
            tenant_id,
            user.id if user else None,
            "refund_transfer_failed",
            "refund",
            refund.id,
            {"invoice_id": refund.invoice_id, "failure_reason": clean_reason},
            commit=False,
        )
        self.db.commit()
        self.db.refresh(refund)
        return refund

    def retry_refund_transfer(
        self,
        tenant_id: int,
        refund_id: int,
        payment_id: Optional[int] = None,
        initiate_gateway: bool = False,
        user: Optional[User] = None,
    ) -> Refund:
        from app.models.payment import PaymentWebhookLog

        invoice_locked, refund = self._lock_invoice_and_refund(tenant_id, refund_id)

        invoice = self.get_invoice(tenant_id, refund.invoice_id, user=user)
        if (refund.refund_method or "").strip().lower() != "upi":
            raise AppException("Transfer retry only applies to UPI/Bank refunds", status_code=422)
        if refund.status != RefundStatus.APPROVED.value:
            raise AppException("Only approved UPI refunds can be retried", status_code=422)
        if refund.refund_status == RefundSettlementStatus.COMPLETED.value:
            raise ConflictException("UPI refund transfer has already settled; duplicate retry blocked")

        # Reconciliation guard: verify settled_at, matching gateway ref, or processed PaymentWebhookLog before retrying
        processed_wh = None
        processed_payload: dict[str, Any] = {}
        tx_candidates: list[str] = []
        if refund.transaction_id is not None:
            linked_pmt = (
                self.db.query(Payment)
                .filter(
                    Payment.id == refund.transaction_id,
                    Payment.tenant_id == tenant_id,
                )
                .first()
            )
            if linked_pmt is not None:
                base_refs = [
                    str(c).strip()
                    for c in (linked_pmt.transaction_id, linked_pmt.gateway_transaction_id)
                    if c and str(c).strip()
                ]
                tx_candidates = list(base_refs)
                if refund.gateway_refund_id:
                    for b in base_refs:
                        tx_candidates.append(f"{b}:{refund.gateway_refund_id}"[:100])
        if tx_candidates or refund.gateway_refund_id:
            wh_q = (
                self.db.query(PaymentWebhookLog)
                .filter(
                    PaymentWebhookLog.tenant_id == tenant_id,
                    PaymentWebhookLog.event_type.in_(["refund.processed", "payment.refunded"]),
                    PaymentWebhookLog.status == "processed",
                )
            )
            if tx_candidates:
                wh_q = wh_q.filter(PaymentWebhookLog.transaction_id.in_(tx_candidates))
            wh_logs = wh_q.order_by(PaymentWebhookLog.id.desc()).all()
            other_upi_count = (
                self.db.query(func.count(Refund.id))
                .filter(
                    Refund.tenant_id == tenant_id,
                    Refund.transaction_id == refund.transaction_id,
                    Refund.id != refund.id,
                    Refund.refund_method == "upi",
                )
                .scalar()
                or 0
            ) if refund.transaction_id is not None else 0
            processed_payload: dict[str, Any] = {}
            for wh in wh_logs:
                p_dict: dict[str, Any] = {}
                if isinstance(wh.payload, dict):
                    p_dict = wh.payload
                elif isinstance(wh.payload, str) and wh.payload.strip():
                    try:
                        parsed = json.loads(wh.payload)
                        if isinstance(parsed, dict):
                            p_dict = parsed
                    except (json.JSONDecodeError, TypeError, ValueError):
                        p_dict = {}
                wh_gw_id = p_dict.get("gateway_refund_id") or p_dict.get("refund_id") or p_dict.get("id")
                if refund.gateway_refund_id and wh_gw_id and str(wh_gw_id) == str(refund.gateway_refund_id):
                    processed_wh = wh
                    processed_payload = p_dict
                    break
                if not wh_gw_id and not refund.gateway_refund_id and int(other_upi_count) == 0:
                    processed_wh = wh
                    processed_payload = p_dict
                    break

        if (
            refund.settled_at is not None
            or (refund.gateway_refund_id and refund.refund_reference == refund.gateway_refund_id)
            or processed_wh is not None
        ):
            refund.refund_status = RefundSettlementStatus.COMPLETED.value
            refund.settled_at = refund.settled_at or datetime.utcnow()
            refund.failure_reason = None
            if processed_wh and processed_payload:
                utr = processed_payload.get("refund_reference") or processed_payload.get("utr")
                if utr and not refund.refund_reference:
                    refund.refund_reference = str(utr).strip()
            self.db.flush()
            self._sync_invoice_refunded_status(invoice_locked)
            self.db.commit()
            self.db.refresh(refund)
            return refund

        eligible_paid = self._eligible_paid_amount(invoice)
        other_active = Decimal(
            str(
                self.db.query(func.coalesce(func.sum(Refund.refund_amount), 0))
                .filter(
                    Refund.invoice_id == invoice.id,
                    Refund.tenant_id == tenant_id,
                    Refund.id != refund.id,
                    or_(
                        Refund.status == RefundStatus.PENDING.value,
                        and_(
                            Refund.status == RefundStatus.APPROVED.value,
                            func.coalesce(Refund.refund_status, RefundSettlementStatus.COMPLETED.value)
                            != RefundSettlementStatus.FAILED.value,
                        ),
                    ),
                )
                .scalar()
                or 0
            )
        )
        if other_active + refund.refund_amount > eligible_paid:
            raise ConflictException(
                "Cannot retry failed UPI transfer: cumulative active refunds would exceed paid invoice amount"
            )

        refund.refund_status = RefundSettlementStatus.AWAITING_TRANSFER.value
        refund.failure_reason = None
        AuditService(self.db).log(
            tenant_id,
            user.id if user else None,
            "refund_transfer_retried",
            "refund",
            refund.id,
            {"invoice_id": refund.invoice_id, "initiate_gateway": initiate_gateway},
            commit=False,
        )
        self.db.commit()

        if initiate_gateway:
            target_pmt_id = payment_id or refund.transaction_id
            if not target_pmt_id:
                raise AppException(
                    "payment_id is required to initiate gateway refund on retry",
                    status_code=422,
                )
            from app.services.upi_service import UPIService
            UPIService(self.db, tenant_id).process_upi_refund(
                payment_id=target_pmt_id,
                amount=refund.refund_amount,
                reason=refund.reason or "UPI refund transfer retry",
                refund_id=refund.id,
                user=user,
            )
            self.db.refresh(refund)
            return refund

        self.db.refresh(refund)
        return refund

    def reject_refund(
        self,
        tenant_id: int,
        refund_id: int,
        reason: Optional[str] = None,
        user: Optional[User] = None,
    ) -> Refund:
        _, refund = self._lock_invoice_and_refund(tenant_id, refund_id)

        self.get_invoice(tenant_id, refund.invoice_id, user=user)

        if refund.status != RefundStatus.PENDING.value:
            raise AppException(
                "Only pending refunds can be rejected"
            )

        refund.status = RefundStatus.REJECTED.value
        refund.refund_status = RefundSettlementStatus.REJECTED.value
        refund.approved_by = None
        if reason:
            cleaned_reason = reason.strip()
            if cleaned_reason:
                refund.reason = (f"{refund.reason} [Rejected: {cleaned_reason}]").strip() if refund.reason else f"[Rejected: {cleaned_reason}]"

        AuditService(self.db).log(
            tenant_id,
            user.id if user else None,
            "refund_rejected",
            "refund",
            refund.id,
            {
                "invoice_id": refund.invoice_id,
                "refund_amount": str(refund.refund_amount),
                "rejection_reason": reason,
            },
        )

        self.db.commit()
        self.db.refresh(refund)

        try:
            from app.services.notification_events import emit_refund_event
            inv_obj = self.db.query(Invoice).filter(Invoice.id == refund.invoice_id).first()
            if inv_obj:
                order_for_notif = self.db.query(Order).filter(Order.id == inv_obj.order_id).first() if inv_obj.order_id else None
                cust_id = order_for_notif.customer_id if order_for_notif else getattr(inv_obj, "customer_id", None)
                emit_refund_event(
                    self.db,
                    refund=refund,
                    invoice=inv_obj,
                    event_type="rejected",
                    customer_id=cust_id,
                    actor_user_id=user.id if user else None,
                    reason=reason,
                )
        except Exception:
            pass

        return refund

    def create_credit_note(
        self,
        tenant_id: int,
        invoice_id: int,
        refund_amount: Decimal,
        reason: str | None,
        approved_by_user_id: int,
        refund_method: str = "store_credit",
        valid_days: int = 90,
        notes: Optional[str] = None,
        customer_consent: bool = False,
        shift_id: Optional[int] = None,
        user: Optional[User] = None,
    ) -> CreditNote:
        from app.schemas.billing import validate_credit_note_notes

        cleaned_notes: Optional[str] = None
        if notes is not None:
            try:
                cleaned_notes = validate_credit_note_notes(notes)
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc

        method_norm = (refund_method or "store_credit").strip().lower()
        if method_norm not in ("cash", "upi", "store_credit"):
            raise AppException(
                "Refund method must be one of: cash, upi, store_credit",
                status_code=422,
            )

        try:
            refund = self.create_refund(
                tenant_id,
                invoice_id,
                refund_amount,
                method_norm,
                reason,
                user=user,
                commit=False,
                customer_consent=customer_consent,
                shift_id=shift_id,
            )

            # Issues a non-redeemable GST Credit Note regardless of method; Store Credit credits CustomerWallet.
            credit_note = self._approve_refund_internal(
                tenant_id,
                refund,
                approved_by_user_id,
                user=user,
                commit=False,
                credit_wallet=(method_norm == "store_credit"),
                store_credit_valid_days=valid_days if valid_days and valid_days > 0 else None,
            )

            if cleaned_notes:
                existing_note = (credit_note.notes or "").strip()
                if existing_note.startswith("GST allocation unavailable:"):
                    credit_note.notes = f"{existing_note} | Note: {cleaned_notes}"
                else:
                    credit_note.notes = cleaned_notes

            self.db.commit()
            self.db.refresh(credit_note)
        except Exception:
            self.db.rollback()
            raise

        try:
            from app.services.sms_service import SMSService

            inv = (
                self.db.query(Invoice)
                .filter(Invoice.id == credit_note.invoice_id, Invoice.tenant_id == tenant_id)
                .first()
            )
            if inv:
                ord_obj = (
                    self.db.query(Order)
                    .filter(Order.id == inv.order_id, Order.tenant_id == tenant_id)
                    .first()
                    if inv.order_id
                    else None
                )
                cust_id = credit_note.customer_id or (ord_obj.customer_id if ord_obj else None)
                ord_num = ord_obj.order_number if ord_obj else inv.invoice_number
                SMSService(self.db).send_return_status_sms(
                    tenant_id=tenant_id,
                    store_id=inv.store_id,
                    customer_id=cust_id,
                    order_id=ord_obj.id if ord_obj else None,
                    order_number=ord_num,
                    return_number=credit_note.credit_note_no,
                    status_label="refunded",
                    refund_amount=credit_note.refund_amount,
                )
        except Exception as sms_exc:
            logger.warning("Could not queue SMS for credit note %s: %s", credit_note.credit_note_no, sms_exc)

        return credit_note

    def get_refund(
        self,
        tenant_id: int,
        refund_id: int,
        user: Optional[User] = None,
    ) -> Refund:
        refund = (
            self.db.query(Refund)
            .filter(
                Refund.id == refund_id,
                Refund.tenant_id == tenant_id,
            )
            .first()
        )

        if not refund:
            raise NotFoundException("Refund not found")

        self.get_invoice(tenant_id, refund.invoice_id, user=user)

        return refund

    def list_refunds(
        self,
        tenant_id: int,
        invoice_id: int | None = None,
        store_id: int | None = None,
        status: Optional[str] = None,
        refund_status: Optional[str] = None,
        refund_method: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        user: Optional[User] = None,
        system_context: bool = False,
    ) -> list[Refund]:
        from app.utils.pagination import escape_like, normalize_date_bounds

        query = self.db.query(Refund).filter(
            Refund.tenant_id == tenant_id
        )

        if invoice_id is not None:
            self.get_invoice(tenant_id, invoice_id, user=user, system_context=system_context)
            query = query.filter(
                Refund.invoice_id == invoice_id
            )
        effective_store_id = None
        if not system_context:
            effective_store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot view refunds for another store",
            )

        needs_invoice_join = bool(effective_store_id is not None or (search and search.strip()))
        if needs_invoice_join:
            query = query.outerjoin(Invoice, Refund.invoice_id == Invoice.id)

        if effective_store_id is not None:
            query = query.filter(Invoice.store_id == effective_store_id)

        if status:
            query = query.filter(func.lower(Refund.status) == status.strip().lower())

        if refund_status:
            query = query.filter(func.lower(Refund.refund_status) == refund_status.strip().lower())

        if refund_method:
            query = query.filter(func.lower(Refund.refund_method) == refund_method.strip().lower())

        if search and search.strip():
            pattern = f"%{escape_like(search.strip())}%"
            query = query.outerjoin(Order, Invoice.order_id == Order.id).outerjoin(
                Customer, Order.customer_id == Customer.id
            ).filter(
                or_(
                    Invoice.invoice_number.ilike(pattern, escape="\\"),
                    Refund.reason.ilike(pattern, escape="\\"),
                    Customer.name.ilike(pattern, escape="\\"),
                    Customer.phone.ilike(pattern, escape="\\"),
                )
            )

        start_dt, end_dt = normalize_date_bounds(date_from, date_to)
        if start_dt is not None:
            query = query.filter(Refund.created_at >= start_dt)

        if end_dt is not None:
            query = query.filter(Refund.created_at <= end_dt)

        query = query.order_by(
            Refund.created_at.desc()
        )

        if page is not None and page_size is not None and page > 0 and page_size > 0:
            query = query.offset((page - 1) * page_size).limit(page_size)

        return query.all()

    def list_refunds_with_counts(
        self,
        tenant_id: int,
        invoice_id: int | None = None,
        store_id: int | None = None,
        status: Optional[str] = None,
        refund_status: Optional[str] = None,
        refund_method: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        user: Optional[User] = None,
        system_context: bool = False,
    ) -> dict:
        from app.utils.pagination import compute_total_pages, count_by_status
        items = self.list_refunds(
            tenant_id=tenant_id,
            invoice_id=invoice_id,
            store_id=store_id,
            status=status,
            refund_status=refund_status,
            refund_method=refund_method,
            search=search,
            page=page,
            page_size=page_size,
            date_from=date_from,
            date_to=date_to,
            user=user,
            system_context=system_context,
        )
        all_filtered = self.list_refunds(
            tenant_id=tenant_id,
            invoice_id=invoice_id,
            store_id=store_id,
            status=status,
            refund_status=refund_status,
            refund_method=refund_method,
            search=search,
            page=None,
            page_size=None,
            date_from=date_from,
            date_to=date_to,
            user=user,
            system_context=system_context,
        )
        total = len(all_filtered)
        effective_store_id = (
            None
            if system_context
            else resolve_effective_store_id(
                self.db,
                user,
                store_id,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot view refunds for another store",
            )
        )
        counts = count_by_status(
            self.db,
            Refund,
            tenant_id,
            Refund.status,
            statuses=("pending", "approved", "rejected"),
            extra_filters=[Invoice.store_id == effective_store_id] if effective_store_id is not None else None,
            joins=[(Invoice, Refund.invoice_id == Invoice.id)] if effective_store_id is not None else None,
        )
        eff_page = page or 1
        eff_size = page_size or total
        return {
            "success": True,
            "message": "Refunds retrieved successfully" if items else "No refunds found",
            "items": items,
            "total": total,
            "page": eff_page,
            "page_size": eff_size,
            "total_pages": compute_total_pages(total, eff_size) if eff_size else (1 if total > 0 else 0),
            "counts": counts,
        }

    def get_refund_receipt(
        self,
        tenant_id: int,
        refund_id: int,
        user: Optional[User] = None,
    ) -> dict:
        refund = self.get_refund(tenant_id, refund_id, user=user)
        invoice = self.get_invoice(tenant_id, refund.invoice_id, user=user)

        order = (
            self.db.query(Order)
            .filter(Order.id == invoice.order_id, Order.tenant_id == tenant_id)
            .first()
            if invoice.order_id
            else None
        )
        store = (
            self.db.query(Store).filter(Store.id == invoice.store_id, Store.tenant_id == tenant_id).first()
            if invoice.store_id
            else None
        )
        _resolved_customer_id = getattr(invoice, "customer_id", None) or (order.customer_id if order else None)
        customer = (
            self.db.query(Customer).filter(Customer.id == _resolved_customer_id, Customer.tenant_id == tenant_id).first()
            if _resolved_customer_id
            else None
        )
        credit_note = (
            self.db.query(CreditNote)
            .filter(CreditNote.refund_id == refund.id, CreditNote.tenant_id == tenant_id)
            .first()
        )
        is_approved = str(refund.status or "").strip().lower() == RefundStatus.APPROVED.value
        approver = (
            self.db.query(User).filter(User.id == refund.approved_by, User.tenant_id == tenant_id).first()
            if (is_approved and refund.approved_by)
            else None
        )

        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()

        from app.services.document_settings_service import DocumentSettingsService
        _ref_store_id = store.id if store else (getattr(invoice, "store_id", None) if invoice else None)
        ref_branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=_ref_store_id,
        )
        business_name = (
            (ref_branding.business_name.strip() if ref_branding.business_name else "")
            or (tenant.name.strip() if tenant and tenant.name else "")
        )
        branch_name = store.name.strip() if store and store.name else ""
        store_name = branch_name or business_name or "Store"
        header_business_name = business_name or store_name
        show_branch_line = branch_name if (business_name and branch_name and branch_name.lower() != business_name.lower()) else None

        store_address = (
            (store.address.strip() if store and store.address else "")
            or (ref_branding.address.strip() if ref_branding.address else "")
            or (tenant.address.strip() if tenant and tenant.address else "")
            or None
        )
        store_phone = (
            (store.phone.strip() if store and store.phone else "")
            or (ref_branding.phone.strip() if ref_branding.phone else "")
            or (tenant.phone.strip() if tenant and tenant.phone else "")
            or None
        )
        gstin = ref_branding.gstin if (ref_branding.show_gstin and ref_branding.gstin) else None

        cust_name = customer.name if customer else "Walk-in Customer"
        cust_phone = (customer.phone or "N/A") if customer else "N/A"
        authorized_by_display = (
            (approver.full_name or approver.email)
            if (is_approved and approver)
            else None
        )
        approver_response_name = (
            authorized_by_display
            if authorized_by_display
            else ("Pending Approval" if str(refund.status or "").lower() == "pending" else "Not Approved")
        )
        cn_no = credit_note.credit_note_no if credit_note else None
        refund_items = self._resolve_refund_items(
            tenant_id,
            refund=refund,
            invoice=invoice,
            order=order,
            credit_note=credit_note,
        )

        sep = "=" * 32
        dashes = "-" * 32
        created_str = refund.created_at.strftime("%Y-%m-%d %H:%M:%S") if refund.created_at else ""

        status_str = (refund.status or "pending").strip().upper()
        refund_status_raw = str(getattr(refund, "refund_status", None) or "").strip()
        refund_status_str = refund_status_raw.replace("_", " ").upper() if refund_status_raw else None
        refund_ref_str = (getattr(refund, "refund_reference", None) or "").strip() or None
        method_str = (refund.refund_method or "").strip().upper()

        item_text_lines: list[str] = []
        if refund_items:
            item_text_lines.append("Returned Items:")
            for it in refund_items:
                qty_s = f"{Decimal(str(it['quantity'])):.2f}".rstrip("0").rstrip(".") or "0"
                p_nm = str(it["product_name"])[:20]
                amt_s = f"Rs. {Decimal(str(it['total_amount'])):.2f}"
                item_text_lines.append(f" {p_nm} ({qty_s}) {amt_s}"[:32])
            item_text_lines.append(dashes)

        thermal_lines = [
            sep,
            f"{header_business_name[:32].center(32)}",
            *( [f"Branch: {show_branch_line}"[:32].center(32)] if show_branch_line else [] ),
            *( [store_address[:32].center(32)] if store_address else [] ),
            *( [f"Tel: {store_phone}"[:32].center(32)] if store_phone else [] ),
            *( [f"GSTIN: {gstin}"[:32].center(32)] if gstin else [] ),
            "REFUND PAYMENT VOUCHER".center(32),
            sep,
            f"Voucher No   : REF-{refund.id}",
            f"Invoice No   : {invoice.invoice_number}",
            *( [f"Credit Note  : {cn_no}"] if cn_no else [] ),
            f"Date         : {created_str}",
            f"Status       : {status_str}",
            *( [f"Settlement   : {refund_status_str}"] if refund_status_str else [] ),
            *( [f"UTR / Ref    : {refund_ref_str}"] if refund_ref_str else [] ),
            dashes,
            f"Customer     : {cust_name}",
            f"Phone        : {cust_phone}",
            dashes,
            *item_text_lines,
            f"Refund Mode  : {method_str}",
            f"REFUND TOTAL : Rs. {refund.refund_amount:.2f}",
            dashes,
            *( [f"Reason       : {refund.reason}"] if refund.reason else [] ),
            *( [f"Authorized By: {authorized_by_display}"] if authorized_by_display else [] ),
            sep,
            "Customer Signature: ____________".center(32),
            *( [str(ref_branding.footer_text)[:32].center(32)] if ref_branding.footer_text else [] ),
            sep,
        ]
        thermal_text = "\n".join(thermal_lines)

        return {
            "refund_id": refund.id,
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "credit_note_no": cn_no,
            "refund_amount": refund.refund_amount,
            "refund_method": refund.refund_method,
            "status": refund.status,
            "refund_status": refund_status_raw or None,
            "refund_reference": refund_ref_str,
            "reason": refund.reason,
            "customer_name": cust_name,
            "customer_phone": cust_phone,
            "business_name": header_business_name,
            "branch_name": branch_name or None,
            "store_name": store_name,
            "store_address": store_address,
            "store_phone": store_phone,
            "gstin": gstin,
            "logo_url": ref_branding.logo_url,
            "footer_text": ref_branding.footer_text,
            "terms_and_conditions": ref_branding.terms_and_conditions,
            "items": refund_items,
            "authorized_by": authorized_by_display,
            "approved_by_name": approver_response_name,
            "created_at": refund.created_at,
            "thermal_text": thermal_text,
        }

    def _generate_refund_receipt_image(self, ctx: Dict[str, Any]) -> bytes:
        from PIL import Image, ImageDraw

        width = 576  # Standard 80mm printable width at 203 DPI
        max_canvas_height = 2400

        img = Image.new("RGB", (width, max_canvas_height), color=(255, 255, 255))
        draw = ImageDraw.Draw(img)

        from app.utils.thermal_printer import load_thermal_pil_fonts
        _fonts, _ = load_thermal_pil_fonts(
            {
                "title": (22, True),
                "head": (17, True),
                "bold": (14, True),
                "regular": (14, False),
                "small": (12, False),
                "big": (18, True),
            }
        )
        font_title = _fonts["title"]
        font_head = _fonts["head"]
        font_bold = _fonts["bold"]
        font_regular = _fonts["regular"]
        font_small = _fonts["small"]
        font_big = _fonts["big"]

        y = 22

        def _wrap_text(text_str: str, font_obj, max_w: int) -> list[str]:
            words = text_str.split()
            if not words:
                return [""]
            lines: list[str] = []
            current = ""
            for word in words:
                candidate = f"{current} {word}".strip() if current else word
                c_bbox = draw.textbbox((0, 0), candidate, font=font_obj)
                if (c_bbox[2] - c_bbox[0]) <= max_w:
                    current = candidate
                else:
                    if current:
                        lines.append(current)
                        current = ""
                    w_bbox = draw.textbbox((0, 0), word, font=font_obj)
                    if (w_bbox[2] - w_bbox[0]) <= max_w:
                        current = word
                    else:
                        chunk = ""
                        for ch in word:
                            t_bbox = draw.textbbox((0, 0), chunk + ch, font=font_obj)
                            if (t_bbox[2] - t_bbox[0]) <= max_w or not chunk:
                                chunk += ch
                            else:
                                lines.append(chunk)
                                chunk = ch
                        current = chunk
            if current:
                lines.append(current)
            return lines or [text_str]

        def draw_centered_wrapped(txt: str, font_obj, fill_rgb=(0, 0, 0), pad_y: int = 6) -> None:
            nonlocal y
            for line_txt in _wrap_text(txt, font_obj, width - 48):
                tb = draw.textbbox((0, 0), line_txt, font=font_obj)
                draw.text(((width - (tb[2] - tb[0])) // 2, y), line_txt, font=font_obj, fill=fill_rgb)
                y += max(18, (tb[3] - tb[1]) + pad_y)

        # Logo rendering from DocumentSettings
        logo_url = ctx.get("logo_url")
        if logo_url:
            try:
                logo_file = self._find_logo_file(logo_url)
                if logo_file and logo_file.is_file():
                    raw_logo = Image.open(str(logo_file))
                    if raw_logo.mode in ("RGBA", "LA") or (raw_logo.mode == "P" and "transparency" in raw_logo.info):
                        rgba = raw_logo.convert("RGBA")
                        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                        flat = Image.alpha_composite(bg, rgba).convert("RGB")
                    else:
                        flat = raw_logo.convert("RGB")
                    max_w, max_h = 240.0, 55.0
                    aspect = flat.width / float(flat.height)
                    if (max_w / aspect) <= max_h:
                        logo_draw_w = int(max_w)
                        logo_draw_h = int(max_w / aspect)
                    else:
                        logo_draw_h = int(max_h)
                        logo_draw_w = int(max_h * aspect)
                    logo_img = flat.resize((logo_draw_w, logo_draw_h), Image.LANCZOS)
                    logo_x = (width - logo_draw_w) // 2
                    img.paste(logo_img, (logo_x, y))
                    y += logo_draw_h + 10
            except Exception:
                pass

        # Business & Branch Header centered with wrapping
        biz_txt = str(ctx.get("business_name") or ctx.get("store_name") or "STORE").upper()
        draw_centered_wrapped(biz_txt, font_title, fill_rgb=(0, 0, 0), pad_y=8)

        branch_name = str(ctx.get("branch_name") or "").strip()
        if branch_name and branch_name.upper() != biz_txt:
            draw_centered_wrapped(f"Branch: {branch_name}", font_bold, fill_rgb=(20, 20, 20), pad_y=6)

        if ctx.get("store_address"):
            draw_centered_wrapped(str(ctx["store_address"]), font_small, fill_rgb=(30, 30, 30), pad_y=5)
        if ctx.get("store_phone"):
            draw_centered_wrapped(f"Tel: {ctx['store_phone']}", font_small, fill_rgb=(30, 30, 30), pad_y=5)
        if ctx.get("gstin"):
            draw_centered_wrapped(f"GSTIN: {ctx['gstin']}", font_small, fill_rgb=(20, 20, 20), pad_y=5)

        y += 4
        draw_centered_wrapped("REFUND PAYMENT VOUCHER", font_head, fill_rgb=(153, 27, 27), pad_y=6)

        def draw_dashed_line(draw_ctx, cur_y, w):
            for x in range(20, w - 20, 10):
                draw_ctx.line([(x, cur_y), (x + 5, cur_y)], fill=(40, 40, 40), width=1)

        draw_dashed_line(draw, y, width)
        y += 14

        def draw_kv(label: str, val: str, font_l=font_regular, font_r=font_bold, fill_l=(25, 25, 25), fill_r=(0, 0, 0)):
            nonlocal y
            val_str = str(val or "")
            l_bbox = draw.textbbox((0, 0), label, font=font_l)
            l_w = l_bbox[2] - l_bbox[0]
            l_h = l_bbox[3] - l_bbox[1]
            max_val_w = max(140, width - 24 - (24 + l_w + 18))
            lines = _wrap_text(val_str, font_r, max_val_w)

            draw.text((24, y), label, font=font_l, fill=fill_l)
            line_y = y
            total_lines_h = 0
            for line_txt in lines:
                r_bbox = draw.textbbox((0, 0), line_txt, font=font_r)
                r_w = r_bbox[2] - r_bbox[0]
                r_h = r_bbox[3] - r_bbox[1]
                draw.text((width - 24 - r_w, line_y), line_txt, font=font_r, fill=fill_r)
                step = max(20, r_h + 6)
                line_y += step
                total_lines_h += step
            y += max(26, max(l_h + 10, total_lines_h + 6))

        # Voucher Details
        draw_kv("Voucher No", f"REF-{ctx.get('refund_id')}")
        draw_kv("Invoice No", str(ctx.get("invoice_number", "")))
        if ctx.get("credit_note_no"):
            draw_kv("Credit Note", str(ctx.get("credit_note_no")))
        created_at = ctx.get("created_at")
        dt_str = created_at.strftime("%Y-%m-%d %H:%M:%S") if isinstance(created_at, datetime) else str(created_at or "")
        draw_kv("Date & Time", dt_str)
        status_val = str(ctx.get("status") or "pending").strip().upper()
        status_fill = (22, 101, 52) if status_val == "APPROVED" else ((180, 83, 9) if status_val == "PENDING" else (185, 28, 28))
        draw_kv("Status", status_val, fill_r=status_fill)
        if ctx.get("refund_status"):
            draw_kv("Settlement", str(ctx["refund_status"]).replace("_", " ").upper(), font_r=font_bold)
        if ctx.get("refund_reference"):
            draw_kv("UTR / Ref", str(ctx["refund_reference"]), font_r=font_regular)

        y += 6
        draw_dashed_line(draw, y, width)
        y += 14

        # Customer Details
        draw_kv("Customer", str(ctx.get("customer_name") or "Walk-in Customer"))
        if ctx.get("customer_phone") and str(ctx.get("customer_phone")) != "N/A":
            draw_kv("Phone", str(ctx.get("customer_phone")))

        # Returned Items
        items = ctx.get("items") or []
        if items:
            y += 6
            draw_dashed_line(draw, y, width)
            y += 14
            draw.text((24, y), "RETURNED ITEMS", font=font_bold, fill=(0, 0, 0))
            y += 24
            for it in items:
                qty_dec = Decimal(str(it.get("quantity") or 0))
                rate_dec = Decimal(str(it.get("unit_price") or 0))
                amt_dec = Decimal(str(it.get("total_amount") or 0))
                qty_lbl = f"{qty_dec:.2f}".rstrip("0").rstrip(".") or "0"
                draw_kv(str(it.get("product_name") or "Item")[:24], f"{qty_lbl} x {rate_dec:.2f} = Rs. {amt_dec:.2f}", font_l=font_small, font_r=font_bold)

        y += 6
        draw_dashed_line(draw, y, width)
        y += 14

        # Payment & Amount Banner Box
        draw_kv("Refund Mode", str(ctx.get("refund_method") or "").upper())
        y += 6

        tot_box_top = y
        draw.rectangle([(20, tot_box_top), (width - 20, tot_box_top + 42)], fill=(254, 242, 242), outline=(185, 28, 28), width=2)
        draw.text((32, tot_box_top + 11), "REFUND TOTAL", font=font_bold, fill=(153, 27, 27))
        amt_str = f"Rs. {Decimal(str(ctx.get('refund_amount', 0))):.2f}"
        amt_bbox = draw.textbbox((0, 0), amt_str, font=font_big)
        amt_w = amt_bbox[2] - amt_bbox[0]
        draw.text((width - 32 - amt_w, tot_box_top + 10), amt_str, font=font_big, fill=(153, 27, 27))
        y += 56

        draw_dashed_line(draw, y, width)
        y += 14

        if ctx.get("reason"):
            draw_kv("Reason", str(ctx["reason"]), font_r=font_regular)
        if ctx.get("authorized_by") and status_val == "APPROVED":
            draw_kv("Authorized By", str(ctx["authorized_by"]))

        y += 6
        draw_dashed_line(draw, y, width)
        y += 22

        draw.text((24, y), "Customer Signature: ____________", font=font_small, fill=(20, 20, 20))
        y += 28
        if ctx.get("footer_text"):
            draw_centered_wrapped(str(ctx["footer_text"]), font_small, fill_rgb=(30, 30, 30), pad_y=6)
        else:
            y += 6

        final_height = min(max_canvas_height, y + 16)
        final_img = img.crop((0, 0, width, final_height))
        draw_final = ImageDraw.Draw(final_img)
        draw_final.rectangle([(6, 6), (width - 7, final_height - 7)], outline=(90, 90, 90), width=1)

        buf = io.BytesIO()
        final_img.save(buf, format="PNG")
        return buf.getvalue()

    def _generate_refund_receipt_html(self, ctx: Dict[str, Any], auto_print: bool = False) -> str:
        created_at = ctx.get("created_at")
        dt_str = created_at.strftime("%Y-%m-%d %H:%M:%S") if isinstance(created_at, datetime) else str(created_at or "")
        status_str = str(ctx.get("status") or "pending").strip().upper()
        amt_str = f"{Decimal(str(ctx.get('refund_amount', 0))):.2f}"
        auto_print_script = "<script>window.onload = function() { window.print(); };</script>" if auto_print else ""

        biz_name = str(ctx.get("business_name") or ctx.get("store_name") or "Store")
        branch_name = str(ctx.get("branch_name") or "").strip()
        branch_html = (
            f'<div class="store-sub" style="font-weight:700;color:#111827;">Branch: {html.escape(branch_name)}</div>'
            if (branch_name and branch_name.lower() != biz_name.lower())
            else ""
        )
        store_addr_html = f'<div class="store-sub">{html.escape(str(ctx["store_address"]))}</div>' if ctx.get("store_address") else ""
        store_phone_html = f'<div class="store-sub">Tel: {html.escape(str(ctx["store_phone"]))}</div>' if ctx.get("store_phone") else ""
        gstin_html = f'<div class="store-sub">GSTIN: {html.escape(str(ctx["gstin"]))}</div>' if ctx.get("gstin") else ""
        cn_html = f'<div class="row"><span class="lbl">Credit Note</span><span class="val">{html.escape(str(ctx["credit_note_no"]))}</span></div>' if ctx.get("credit_note_no") else ""
        phone_html = f'<div class="row"><span class="lbl">Phone</span><span class="val">{html.escape(str(ctx["customer_phone"]))}</span></div>' if (ctx.get("customer_phone") and ctx.get("customer_phone") != "N/A") else ""
        reason_html = f'<div class="row"><span class="lbl">Reason</span><span class="val">{html.escape(str(ctx["reason"]))}</span></div>' if ctx.get("reason") else ""
        auth_html = (
            f'<div class="row"><span class="lbl">Authorized By</span><span class="val">{html.escape(str(ctx["authorized_by"]))}</span></div>'
            if (ctx.get("authorized_by") and status_str == "APPROVED")
            else ""
        )
        footer_html = f'<div class="footer-msg">{html.escape(str(ctx["footer_text"]))}</div>' if ctx.get("footer_text") else ""

        items = ctx.get("items") or []
        items_html = ""
        if items:
            rows = []
            for it in items:
                qty_s = f"{Decimal(str(it.get('quantity') or 0)):.2f}".rstrip("0").rstrip(".") or "0"
                rate_s = f"{Decimal(str(it.get('unit_price') or 0)):.2f}"
                tot_s = f"{Decimal(str(it.get('total_amount') or 0)):.2f}"
                rows.append(
                    f'<div class="row"><span class="lbl">{html.escape(str(it.get("product_name") or "Item"))} ({qty_s}x{rate_s})</span>'
                    f'<span class="val">Rs. {tot_s}</span></div>'
                )
            items_html = '<div class="divider"></div><div class="lbl" style="font-weight:700;margin-bottom:4px;">RETURNED ITEMS</div>' + "".join(rows)

        if status_str == "APPROVED":
            badge_style = "background:#dcfce7;color:#15803d;"
        elif status_str == "PENDING":
            badge_style = "background:#fef3c7;color:#b45309;"
        else:
            badge_style = "background:#fee2e2;color:#b91c1c;"

        logo_html = ""
        logo_url = ctx.get("logo_url")
        if logo_url:
            logo_file = self._find_logo_file(logo_url)
            if logo_file and logo_file.is_file():
                try:
                    import base64
                    ext = logo_file.suffix.lower().replace(".", "")
                    mime = "image/png" if ext == "png" else "image/jpeg"
                    with open(logo_file, "rb") as _f:
                        b64_data = base64.b64encode(_f.read()).decode("utf-8")
                    logo_html = f'<div style="text-align: center; margin-bottom: 8px;"><img src="data:{mime};base64,{b64_data}" alt="Logo" style="max-height: 50px; max-width: 180px; object-fit: contain; " /></div>'
                except Exception:
                    logo_html = f'<div style="text-align: center; margin-bottom: 8px;"><img src="{logo_url}" alt="Logo" style="max-height: 50px; max-width: 180px; object-fit: contain; " /></div>'
            else:
                logo_html = f'<div style="text-align: center; margin-bottom: 8px;"><img src="{logo_url}" alt="Logo" style="max-height: 50px; max-width: 180px; object-fit: contain; " /></div>'

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Refund Voucher REF-{ctx.get('refund_id')}</title>
<style>
  body {{
    font-family: 'Courier New', Courier, monospace, system-ui;
    background-color: #f3f4f6;
    margin: 0;
    padding: 20px;
    display: flex;
    justify-content: center;
  }}
  .ticket {{
    width: 320px;
    background: #ffffff;
    border: 1px solid #d1d5db;
    border-radius: 8px;
    padding: 16px;
    color: #000000;
    font-size: 13px;
    line-height: 1.4;
  }}
  .store-name {{
    font-size: 18px;
    font-weight: 800;
    text-align: center;
    text-transform: uppercase;
    margin-bottom: 2px;
  }}
  .store-sub {{
    font-size: 11px;
    text-align: center;
    color: #374151;
  }}
  .voucher-title {{
    font-size: 14px;
    font-weight: 700;
    text-align: center;
    color: #991b1b;
    margin-top: 8px;
    letter-spacing: 0.5px;
  }}
  .divider {{
    border-top: 1px dashed #4b5563;
    margin: 10px 0;
  }}
  .row {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 12px;
    margin: 5px 0;
  }}
  .lbl {{
    color: #1f2937;
    flex-shrink: 0;
  }}
  .val {{
    font-weight: 600;
    color: #000000;
    text-align: right;
    word-break: break-word;
  }}
  .status-badge {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 4px;
    font-size: 11px;
    font-weight: bold;
  }}
  .amount-card {{
    background: #fef2f2;
    border: 1px solid #b91c1c;
    border-radius: 6px;
    padding: 8px 12px;
    margin: 10px 0;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }}
  .amount-lbl {{
    font-weight: bold;
    color: #991b1b;
  }}
  .amount-val {{
    font-size: 16px;
    font-weight: 800;
    color: #991b1b;
  }}
  .signature-box {{
    margin-top: 14px;
    font-size: 11px;
    color: #1f2937;
  }}
  .footer-msg {{
    text-align: center;
    font-size: 11px;
    color: #374151;
    margin-top: 10px;
  }}
  @media print {{
    body {{
      background: none;
      padding: 0;
    }}
    .ticket {{
      box-shadow: none;
      border: none;
      width: 100%;
    }}
  }}
</style>
</head>
<body>
<div class="ticket">
  {logo_html}
  <div class="store-name">{html.escape(biz_name)}</div>
  {branch_html}
  {store_addr_html}
  {store_phone_html}
  {gstin_html}
  <div class="voucher-title">REFUND PAYMENT VOUCHER</div>
  <div class="divider"></div>
  <div class="row"><span class="lbl">Voucher No</span><span class="val">REF-{html.escape(str(ctx.get('refund_id')))}</span></div>
  <div class="row"><span class="lbl">Invoice No</span><span class="val">{html.escape(str(ctx.get('invoice_number')))}</span></div>
  {cn_html}
  <div class="row"><span class="lbl">Date & Time</span><span class="val">{html.escape(dt_str)}</span></div>
  <div class="row"><span class="lbl">Status</span><span class="status-badge" style="{badge_style}">{html.escape(status_str)}</span></div>
  {f'<div class="row"><span class="lbl">Settlement</span><span class="val">{html.escape(str(ctx["refund_status"]).replace("_", " ").upper())}</span></div>' if ctx.get("refund_status") else ''}
  {f'<div class="row"><span class="lbl">UTR / Ref</span><span class="val">{html.escape(str(ctx["refund_reference"]))}</span></div>' if ctx.get("refund_reference") else ''}
  <div class="divider"></div>
  <div class="row"><span class="lbl">Customer</span><span class="val">{html.escape(str(ctx.get('customer_name', 'Walk-in Customer')))}</span></div>
  {phone_html}
  {items_html}
  <div class="divider"></div>
  <div class="row"><span class="lbl">Refund Mode</span><span class="val">{html.escape(str(ctx.get('refund_method') or '').upper())}</span></div>
  <div class="amount-card">
    <span class="amount-lbl">REFUND TOTAL</span>
    <span class="amount-val">Rs. {amt_str}</span>
  </div>
  <div class="divider"></div>
  {reason_html}
  {auth_html}
  <div class="signature-box">Customer Signature: __________________</div>
  {footer_html}
</div>
{auto_print_script}
</body>
</html>"""

    def _generate_refund_receipt_pdf(self, ctx: Dict[str, Any]) -> bytes:
        from PIL import Image
        from reportlab.lib import colors
        from reportlab.lib.utils import ImageReader, simpleSplit
        from reportlab.pdfgen import canvas
        from app.utils.thermal_printer import register_reportlab_thermal_fonts

        page_width = 80.0 / 25.4 * 72.0  # 226.77pt crisp 80mm thermal roll
        margin = 14.0
        content_w = page_width - 2.0 * margin

        curr_sym = "₹"
        reg_font, bold_font, has_curr = register_reportlab_thermal_fonts(require_char=curr_sym)
        curr = "₹" if has_curr else "Rs. "

        logo_reader = None
        logo_dims = (0.0, 0.0)
        logo_url = ctx.get("logo_url")
        if logo_url:
            try:
                logo_file = self._find_logo_file(logo_url)
                if logo_file and logo_file.is_file():
                    raw_logo = Image.open(str(logo_file))
                    if raw_logo.mode in ("RGBA", "LA") or (raw_logo.mode == "P" and "transparency" in raw_logo.info):
                        rgba = raw_logo.convert("RGBA")
                        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                        flat = Image.alpha_composite(bg, rgba).convert("RGB")
                    else:
                        flat = raw_logo.convert("RGB")
                    max_w, max_h = 96.0, 28.0
                    aspect = flat.width / float(flat.height or 1)
                    if (max_w / aspect) <= max_h:
                        lw, lh = max_w, max_w / aspect
                    else:
                        lh, lw = max_h, max_h * aspect
                    lbuf = io.BytesIO()
                    flat.save(lbuf, format="PNG")
                    lbuf.seek(0)
                    logo_reader = ImageReader(lbuf)
                    logo_dims = (lw, lh)
            except Exception:
                logo_reader = None

        biz_name = str(ctx.get("business_name") or ctx.get("store_name") or "Store").strip()
        branch_name = str(ctx.get("branch_name") or "").strip()
        show_branch = branch_name if (branch_name and branch_name.lower() != biz_name.lower()) else None
        status_val = str(ctx.get("status") or "pending").strip().upper()
        created_at = ctx.get("created_at")
        dt_str = created_at.strftime("%d-%m-%Y %H:%M:%S") if isinstance(created_at, datetime) else str(created_at or "")

        def _draw_pass(c: canvas.Canvas, start_y: float) -> float:
            y = start_y

            def draw_center(text: str, fnt: str, sz: float, step: float = 9.0, fill=colors.black) -> None:
                nonlocal y
                for line in (simpleSplit(text, fnt, sz, content_w) or [text]):
                    c.setFont(fnt, sz)
                    c.setFillColor(fill)
                    c.drawCentredString(page_width / 2.0, y, line)
                    y -= step

            def draw_dashed(gap_after: float = 7.0) -> None:
                nonlocal y
                c.saveState()
                c.setStrokeColor(colors.black)
                c.setLineWidth(0.75)
                c.setDash(2.6, 2.0)
                c.line(margin, y, page_width - margin, y)
                c.restoreState()
                y -= gap_after

            def draw_kv(label: str, val: str, fl: str = reg_font, fr: str = bold_font, sz: float = 7.0, step: float = 9.5) -> None:
                nonlocal y
                lbl_s = str(label or "")
                val_s = str(val or "")
                c.setFont(fl, sz)
                c.setFillColor(colors.black)
                lbl_w = c.stringWidth(lbl_s, fl, sz)
                c.drawString(margin, y, lbl_s)
                avail_w = max(55.0, content_w - lbl_w - 8.0)
                v_lines = simpleSplit(val_s, fr, sz, avail_w) or [val_s]
                c.setFont(fr, sz)
                for idx_l, v_ln in enumerate(v_lines):
                    c.drawRightString(page_width - margin, y - (idx_l * step), v_ln)
                y -= max(step, len(v_lines) * step) + 1.5

            if logo_reader is not None:
                lw, lh = logo_dims
                c.drawImage(logo_reader, (page_width - lw) / 2.0, y - lh, width=lw, height=lh)
                y -= lh + 8.0

            draw_center(biz_name.upper(), bold_font, 9.5, step=11.0)
            if show_branch:
                draw_center(f"Branch: {show_branch}", bold_font, 7.5, step=9.5)
            if ctx.get("store_address"):
                draw_center(str(ctx["store_address"]), reg_font, 6.5, step=8.2)
            if ctx.get("store_phone"):
                draw_center(f"Tel: {ctx['store_phone']}", reg_font, 6.5, step=8.2)
            if ctx.get("gstin"):
                draw_center(f"GSTIN: {ctx['gstin']}", reg_font, 6.5, step=8.2)

            y -= 2.0
            draw_center("REFUND PAYMENT VOUCHER", bold_font, 8.2, step=10.5)
            draw_dashed(8.0)

            draw_kv("Voucher No", f"REF-{ctx.get('refund_id')}")
            draw_kv("Invoice No", str(ctx.get("invoice_number") or ""))
            if ctx.get("credit_note_no"):
                draw_kv("Credit Note", str(ctx["credit_note_no"]))
            draw_kv("Date & Time", dt_str)
            draw_kv("Status", status_val)
            if ctx.get("refund_status"):
                draw_kv("Settlement", str(ctx["refund_status"]).replace("_", " ").upper())
            if ctx.get("refund_reference"):
                draw_kv("UTR / Ref", str(ctx["refund_reference"]))

            draw_dashed(8.0)
            draw_kv("Customer", str(ctx.get("customer_name") or "Walk-in Customer"))
            if ctx.get("customer_phone") and str(ctx.get("customer_phone")) != "N/A":
                draw_kv("Phone", str(ctx["customer_phone"]))

            items = ctx.get("items") or []
            if items:
                draw_dashed(8.0)
                c.setFont(bold_font, 7.0)
                c.setFillColor(colors.black)
                c.drawString(margin, y, "RETURNED ITEMS")
                y -= 10.0
                for it in items:
                    p_name = str(it.get("product_name") or "Item")
                    qty_dec = Decimal(str(it.get("quantity") or 0))
                    rate_dec = Decimal(str(it.get("unit_price") or 0))
                    tot_dec = Decimal(str(it.get("total_amount") or 0))
                    qty_s = f"{qty_dec:.2f}".rstrip("0").rstrip(".") or "0"
                    c.setFont(reg_font, 6.8)
                    for nm_ln in (simpleSplit(p_name, reg_font, 6.8, content_w) or [p_name]):
                        c.drawString(margin, y, nm_ln)
                        y -= 8.5
                    draw_kv(f"  {qty_s} x {curr}{rate_dec:.2f}", f"{curr}{tot_dec:.2f}", sz=6.8, step=8.8)

            draw_dashed(8.0)
            draw_kv("Refund Mode", str(ctx.get("refund_method") or "").upper())

            # Highlighted Total Band (crisp vector dark border & bold black text)
            y -= 2.0
            box_h = 18.0
            c.saveState()
            c.setStrokeColor(colors.black)
            c.setLineWidth(1.0)
            c.rect(margin, y - box_h + 4.0, content_w, box_h, fill=0, stroke=1)
            c.setFont(bold_font, 8.0)
            c.setFillColor(colors.black)
            c.drawString(margin + 5.0, y - 9.0, "REFUND TOTAL")
            tot_amt_str = f"{curr}{Decimal(str(ctx.get('refund_amount', 0))):.2f}"
            c.drawRightString(page_width - margin - 5.0, y - 9.0, tot_amt_str)
            c.restoreState()
            y -= (box_h + 4.0)

            draw_dashed(8.0)
            if ctx.get("reason"):
                draw_kv("Reason", str(ctx["reason"]), fr=reg_font, sz=6.8, step=8.8)
            if ctx.get("authorized_by") and status_val == "APPROVED":
                draw_kv("Authorized By", str(ctx["authorized_by"]), sz=6.8, step=8.8)

            draw_dashed(10.0)
            c.setFont(reg_font, 6.6)
            c.setFillColor(colors.black)
            c.drawString(margin, y, "Customer Signature: ____________________")
            y -= 12.0

            if ctx.get("footer_text"):
                draw_center(str(ctx["footer_text"]), reg_font, 6.4, step=8.0)

            return y

        top_pad = 14.0
        bottom_pad = 8.0
        m_buf = io.BytesIO()
        m_canvas = canvas.Canvas(m_buf, pagesize=(page_width, 1200.0))
        end_y = _draw_pass(m_canvas, 0.0)
        page_height = max(140.0, top_pad + abs(end_y) + bottom_pad)

        out_buf = io.BytesIO()
        c = canvas.Canvas(out_buf, pagesize=(page_width, page_height), pageCompression=0)
        _draw_pass(c, page_height - top_pad)
        c.showPage()
        c.save()
        out_buf.seek(0)
        return out_buf.getvalue()

    def export_refund_receipt_thermal(
        self,
        user: User,
        refund_id: int,
        mode: Any = "preview",
        request: Optional[Any] = None,
    ) -> Response:
        receipt_data = self.get_refund_receipt(user.tenant_id, refund_id, user=user)

        mode_val = str(getattr(mode, "value", mode) or "preview").lower().strip()

        # Check if caller wants JSON (e.g. Accept: application/json without explicit query param)
        if request is not None and hasattr(request, "query_params") and hasattr(request, "headers"):
            if "mode" not in request.query_params and "application/json" in request.headers.get("accept", ""):
                mode_val = "json"

        # 1. Preview mode (Default) -> Visual 80mm receipt PNG rendered directly in Swagger UI
        if mode_val == RefundThermalMode.preview.value:
            img_bytes = self._generate_refund_receipt_image(receipt_data)
            return Response(
                content=img_bytes,
                media_type="image/png",
                headers={
                    "Content-Disposition": f"inline; filename=refund_receipt_{refund_id}_thermal.png",
                    "X-Refund-Print-Type": "80mm-PNG-Preview",
                },
            )

        # 2. View mode -> Inline styled HTML page with auto-print dialog
        if mode_val == RefundThermalMode.view.value:
            html_content = self._generate_refund_receipt_html(receipt_data, auto_print=True)
            return HTMLResponse(
                content=html_content,
                status_code=200,
                headers={"Content-Disposition": f"inline; filename=refund_receipt_{refund_id}_thermal.html"},
            )

        # 3. Download mode -> ESC/POS text file attachment download
        if mode_val == RefundThermalMode.download.value:
            text_payload = receipt_data["thermal_text"]
            return Response(
                content=text_payload.encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f"attachment; filename=refund_receipt_{refund_id}_thermal.txt",
                    "X-Refund-Print-Type": "ESC/POS",
                },
            )

        # 4. PDF mode -> 80mm Thermal Receipt PDF download
        if mode_val == RefundThermalMode.pdf.value:
            pdf_bytes = self._generate_refund_receipt_pdf(receipt_data)
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f"attachment; filename=refund_receipt_{refund_id}_thermal.pdf",
                    "X-Refund-Print-Type": "80mm-PDF",
                },
            )

        # 5. HTML mode -> Styled raw HTML layout
        if mode_val == RefundThermalMode.html.value:
            html_content = self._generate_refund_receipt_html(receipt_data, auto_print=False)
            return HTMLResponse(
                content=html_content,
                status_code=200,
                headers={"Content-Disposition": f"inline; filename=refund_receipt_{refund_id}_thermal.html"},
            )

        # 6. JSON mode -> Structured JSON payload
        if mode_val == RefundThermalMode.json.value:
            html_content = self._generate_refund_receipt_html(receipt_data, auto_print=False)
            response_data = RefundThermalResponse(
                success=True,
                message="Refund receipt voucher generated successfully",
                refund_id=receipt_data["refund_id"],
                invoice_id=receipt_data["invoice_id"],
                invoice_number=receipt_data["invoice_number"],
                credit_note_no=receipt_data.get("credit_note_no"),
                refund_amount=receipt_data["refund_amount"],
                refund_method=receipt_data["refund_method"],
                status=receipt_data["status"],
                refund_status=receipt_data.get("refund_status"),
                refund_reference=receipt_data.get("refund_reference"),
                reason=receipt_data.get("reason"),
                customer_name=receipt_data["customer_name"],
                customer_phone=receipt_data["customer_phone"],
                store_name=receipt_data["store_name"],
                approved_by_name=receipt_data["approved_by_name"],
                created_at=receipt_data["created_at"],
                thermal_text=receipt_data["thermal_text"],
                html=html_content,
            )
            return JSONResponse(content=response_data.model_dump(mode="json"))

        # 7. Text mode -> Raw ESC/POS text printer stream
        text_payload = receipt_data["thermal_text"]
        return Response(
            content=text_payload.encode("utf-8"),
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f"inline; filename=refund_receipt_{refund_id}_thermal.txt",
                "X-Refund-Print-Type": "ESC/POS",
            },
        )

    def list_credit_notes(
        self,
        tenant_id: int,
        invoice_id: int | None = None,
        store_id: int | None = None,
        credit_note_no: Optional[str] = None,
        status: Optional[str] = None,
        customer_id: Optional[int] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        user: Optional[User] = None,
        system_context: bool = False,
    ) -> list[CreditNote]:
        query = self.db.query(CreditNote).filter(
            CreditNote.tenant_id == tenant_id
        )

        if invoice_id is not None:
            self.get_invoice(tenant_id, invoice_id, user=user, system_context=system_context)
            query = query.filter(
                CreditNote.invoice_id == invoice_id
            )
        if not system_context:
            effective_store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot view credit notes for another store",
            )
            if effective_store_id is not None:
                query = query.join(
                    Invoice,
                    CreditNote.invoice_id == Invoice.id,
                ).filter(Invoice.store_id == effective_store_id)

        from app.utils.pagination import escape_like, normalize_date_bounds

        if credit_note_no:
            query = query.filter(
                CreditNote.credit_note_no.ilike(f"%{escape_like(credit_note_no.strip())}%", escape="\\")
            )

        if status:
            query = query.filter(func.lower(CreditNote.status) == status.strip().lower())

        if customer_id is not None:
            query = query.filter(CreditNote.customer_id == customer_id)

        start_dt, end_dt = normalize_date_bounds(date_from, date_to)
        if start_dt is not None:
            query = query.filter(CreditNote.created_at >= start_dt)

        if end_dt is not None:
            query = query.filter(CreditNote.created_at <= end_dt)

        query = query.order_by(
            CreditNote.created_at.desc()
        )

        if page is not None and page_size is not None and page > 0 and page_size > 0:
            query = query.offset((page - 1) * page_size).limit(page_size)

        return query.all()

    def list_credit_notes_with_counts(
        self,
        tenant_id: int,
        invoice_id: int | None = None,
        store_id: int | None = None,
        credit_note_no: Optional[str] = None,
        status: Optional[str] = None,
        customer_id: Optional[int] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        user: Optional[User] = None,
        system_context: bool = False,
    ) -> dict:
        from app.utils.pagination import compute_total_pages, count_by_status
        items = self.list_credit_notes(
            tenant_id=tenant_id,
            invoice_id=invoice_id,
            store_id=store_id,
            credit_note_no=credit_note_no,
            status=status,
            customer_id=customer_id,
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
            user=user,
            system_context=system_context,
        )
        all_filtered = self.list_credit_notes(
            tenant_id=tenant_id,
            invoice_id=invoice_id,
            store_id=store_id,
            credit_note_no=credit_note_no,
            status=status,
            customer_id=customer_id,
            date_from=date_from,
            date_to=date_to,
            page=None,
            page_size=None,
            user=user,
            system_context=system_context,
        )
        total = len(all_filtered)
        effective_store_id = (
            None
            if system_context
            else resolve_effective_store_id(
                self.db,
                user,
                store_id,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot view refunds for another store",
            )
        )
        counts = count_by_status(
            self.db,
            CreditNote,
            tenant_id,
            CreditNote.status,
            statuses=("issued", "partially_redeemed", "redeemed", "expired"),
            extra_filters=[Invoice.store_id == effective_store_id] if effective_store_id is not None else None,
            joins=[(Invoice, CreditNote.invoice_id == Invoice.id)] if effective_store_id is not None else None,
        )
        eff_page = page or 1
        eff_size = page_size or total
        return {
            "success": True,
            "message": "Credit notes retrieved successfully" if items else "No credit notes found",
            "items": items,
            "total": total,
            "page": eff_page,
            "page_size": eff_size,
            "total_pages": compute_total_pages(total, eff_size) if eff_size else (1 if total > 0 else 0),
            "counts": counts,
        }

    def get_credit_note(
        self,
        tenant_id: int,
        credit_note_id: int,
        user: Optional[User] = None,
        system_context: bool = False,
    ) -> CreditNote:
        credit_note = (
            self.db.query(CreditNote)
            .filter(
                CreditNote.id == credit_note_id,
                CreditNote.tenant_id == tenant_id,
            )
            .first()
        )

        if not credit_note:
            raise NotFoundException(
                "Credit note not found"
            )

        self.get_invoice(tenant_id, credit_note.invoice_id, user=user, system_context=system_context)

        return credit_note

    def get_credit_note_by_number(
        self,
        tenant_id: int,
        credit_note_no: str,
        user: Optional[User] = None,
        system_context: bool = False,
    ) -> CreditNote:
        cn_num = credit_note_no.strip() if credit_note_no else ""
        if not cn_num:
            raise NotFoundException("Credit note number cannot be empty")

        credit_note = (
            self.db.query(CreditNote)
            .filter(
                CreditNote.tenant_id == tenant_id,
                CreditNote.credit_note_no == cn_num,
            )
            .first()
        )
        if not credit_note:
            raise NotFoundException(f"Credit note '{cn_num}' not found")

        self.get_invoice(tenant_id, credit_note.invoice_id, user=user, system_context=system_context)
        return credit_note

    def validate_credit_note(
        self,
        tenant_id: int,
        credit_note_no: str,
        bill_amount: Optional[Decimal] = None,
        user: Optional[User] = None,
    ) -> dict:
        cn = self.get_credit_note_by_number(tenant_id, credit_note_no, user=user)

        now_ts = datetime.utcnow()
        is_expired = False
        if cn.valid_until and cn.valid_until < now_ts:
            is_expired = True

        balance = cn.balance_amount if cn.balance_amount is not None else cn.refund_amount
        status = cn.status or "issued"

        is_valid = True
        msg = "Credit note is valid and available for redemption"

        if not bool(getattr(cn, "is_redeemable", False)) or getattr(cn, "document_type", None) in ("gst_credit_note", "non_gst_credit_note"):
            is_valid = False
            msg = "Credit Note is a non-redeemable document; store credit balance is maintained in Customer Wallet"
        elif status not in ("issued", "partially_redeemed"):
            is_valid = False
            msg = f"Credit note cannot be redeemed: current status is '{status}'"
        elif is_expired:
            is_valid = False
            msg = f"Credit note expired on {cn.valid_until.strftime('%Y-%m-%d')}"
        elif balance <= Decimal("0.00"):
            is_valid = False
            msg = "Credit note has zero remaining balance"

        applicable_amt = Decimal("0.00")
        if is_valid and balance > Decimal("0.00"):
            if bill_amount is not None and bill_amount > Decimal("0.00"):
                applicable_amt = min(balance, bill_amount)
            else:
                applicable_amt = balance

        invoice = self.db.query(Invoice).filter(Invoice.id == cn.invoice_id).first()
        order = self.db.query(Order).filter(Order.id == invoice.order_id).first() if invoice and invoice.order_id else None
        customer = self.db.query(Customer).filter(Customer.id == (cn.customer_id or (order.customer_id if order else None))).first()

        return {
            "valid": is_valid,
            "credit_note_id": cn.id,
            "credit_note_no": cn.credit_note_no,
            "status": status,
            "total_amount": cn.refund_amount,
            "balance_amount": balance,
            "applicable_amount": applicable_amt,
            "customer_id": customer.id if customer else None,
            "customer_name": customer.name if customer else None,
            "customer_phone": customer.phone if customer else None,
            "valid_until": cn.valid_until,
            "is_expired": is_expired,
            "message": msg,
        }

    def redeem_credit_note(
        self,
        tenant_id: int,
        credit_note_no: str,
        amount_to_redeem: Decimal,
        invoice_id: Optional[int] = None,
        order_id: Optional[int] = None,
        notes: Optional[str] = None,
        user: Optional[User] = None,
        commit: bool = True,
    ) -> dict:
        from app.core.exceptions import ConflictException
        from app.models.credit_note_redemption import CreditNoteRedemption

        amt_dec = Decimal(str(amount_to_redeem)).quantize(Decimal("0.01"))
        if amt_dec <= Decimal("0.00"):
            raise AppException("Redemption amount must be greater than zero")

        cn_clean_no = credit_note_no.strip() if credit_note_no else ""
        if not cn_clean_no:
            raise NotFoundException("Credit note number cannot be empty")

        is_standalone_bill = bool(commit and (invoice_id is not None or order_id is not None))

        target_invoice = None
        target_order = None

        # Consistent global lock ordering for standalone bill settlement: Order -> Invoice -> CreditNote
        if is_standalone_bill:
            lock_invoice_id = invoice_id
            if lock_invoice_id is None and order_id is not None:
                lock_invoice_id = (
                    self.db.query(Invoice.id)
                    .filter(Invoice.order_id == order_id, Invoice.tenant_id == tenant_id)
                    .scalar()
                )

            if lock_invoice_id is not None:
                self.get_invoice(tenant_id, lock_invoice_id, user=user)
                target_order, target_invoice = self._lock_order_then_invoice(tenant_id, lock_invoice_id)
                if target_order is not None:
                    enforce_single_store_access(
                        self.db,
                        user,
                        target_order.store_id,
                        cross_store_msg="Access denied: order belongs to another store",
                        not_found_msg="Order not found",
                    )
            elif order_id is not None:
                target_order = (
                    self.db.query(Order)
                    .populate_existing()
                    .filter(Order.id == order_id, Order.tenant_id == tenant_id)
                    .with_for_update()
                    .first()
                )
                if not target_order:
                    raise NotFoundException("Order not found")

                enforce_single_store_access(
                    self.db,
                    user,
                    target_order.store_id,
                    cross_store_msg="Access denied: order belongs to another store",
                    not_found_msg="Order not found",
                )

        cn = (
            self.db.query(CreditNote)
            .filter(
                CreditNote.tenant_id == tenant_id,
                CreditNote.credit_note_no == cn_clean_no,
            )
            .with_for_update()
            .first()
        )
        if not cn:
            raise NotFoundException(f"Credit note '{credit_note_no}' not found")

        if not bool(getattr(cn, "is_redeemable", False)) or getattr(cn, "document_type", None) in ("gst_credit_note", "non_gst_credit_note"):
            raise AppException(
                "Credit Notes are non-redeemable tax/refund documents; use Customer Wallet balance ('wallet' payment mode) at checkout",
                status_code=422,
            )

        cn_invoice = self.get_invoice(tenant_id, cn.invoice_id, user=user)

        if not is_standalone_bill:
            if invoice_id is not None:
                target_invoice = self.get_invoice(tenant_id, invoice_id, user=user)
            if order_id is not None:
                target_order = (
                    self.db.query(Order)
                    .filter(
                        Order.id == order_id,
                        Order.tenant_id == tenant_id,
                    )
                    .first()
                )
                if not target_order:
                    raise NotFoundException("Order not found")

                enforce_single_store_access(
                    self.db,
                    user,
                    target_order.store_id,
                    cross_store_msg="Access denied: order belongs to another store",
                    not_found_msg="Order not found",
                )

        if target_invoice is not None:
            inv_status = (target_invoice.status or "").strip().lower()
            if inv_status in ("cancelled", "void"):
                raise AppException("Cannot redeem credit note against a cancelled invoice", status_code=422)
            if is_standalone_bill:
                if inv_status == "refunded":
                    raise AppException("Cannot redeem credit note against a refunded invoice", status_code=422)
                if inv_status == "paid":
                    raise ConflictException("Invoice is already fully paid")

        if target_order is not None:
            ord_status = (target_order.status or "").strip().lower()
            if ord_status in ("cancelled", "void"):
                raise AppException("Cannot redeem credit note against a cancelled order", status_code=422)
            if is_standalone_bill:
                if ord_status in ("refunded", "returned"):
                    raise AppException("Cannot redeem credit note against a refunded/returned order", status_code=422)
                if target_invoice is None and (target_order.payment_status or "").strip().lower() == "paid":
                    raise ConflictException("Order is already fully paid")

        if target_invoice is not None and target_order is not None:
            if target_invoice.order_id != target_order.id:
                raise AppException(
                    f"Order {target_order.id} does not match Invoice {target_invoice.id}",
                    status_code=422,
                )

        if cn_invoice and cn_invoice.store_id is not None:
            if target_invoice is not None and target_invoice.store_id is not None and target_invoice.store_id != cn_invoice.store_id:
                raise AppException("Cannot redeem credit note from a different store", status_code=409)
            if target_order is not None and target_order.store_id is not None and target_order.store_id != cn_invoice.store_id:
                raise AppException("Cannot redeem credit note against an order from a different store", status_code=409)

        cn_customer_id = cn.customer_id or (cn_invoice.order.customer_id if cn_invoice and cn_invoice.order else None)
        target_customer_id = None
        if target_order is not None:
            target_customer_id = target_order.customer_id
        elif target_invoice is not None and target_invoice.order:
            target_customer_id = target_invoice.order.customer_id

        if cn_customer_id is not None and (target_invoice is not None or target_order is not None):
            if target_customer_id != cn_customer_id:
                raise AppException(
                    "Credit note belongs to a different customer than the target order/invoice",
                    status_code=422,
                )

        now_ts = datetime.utcnow()
        if cn.valid_until and cn.valid_until < now_ts:
            raise AppException(f"Cannot redeem: Credit note expired on {cn.valid_until.strftime('%Y-%m-%d')}")

        current_status = cn.status or "issued"
        if current_status not in ("issued", "partially_redeemed"):
            raise AppException(f"Cannot redeem credit note with status '{current_status}'")

        current_balance = Decimal(str(cn.balance_amount if cn.balance_amount is not None else cn.refund_amount)).quantize(Decimal("0.01"))
        if amt_dec > current_balance:
            raise AppException(
                f"Requested redemption amount ({amt_dec:.2f}) exceeds available balance ({current_balance:.2f})"
            )

        effective_invoice_id = target_invoice.id if target_invoice is not None else invoice_id
        effective_order_id = target_order.id if target_order is not None else order_id

        if is_standalone_bill:
            bill_total = Decimal(
                str(
                    target_invoice.total_amount
                    if target_invoice is not None
                    else (target_order.total_amount if target_order is not None else 0)
                )
            ).quantize(Decimal("0.01"))

            pay_conds = []
            redemp_conds = []
            if effective_invoice_id is not None:
                pay_conds.append(Payment.invoice_id == effective_invoice_id)
                redemp_conds.append(CreditNoteRedemption.invoice_id == effective_invoice_id)
            if effective_order_id is not None:
                pay_conds.append(Payment.order_id == effective_order_id)
                redemp_conds.append(CreditNoteRedemption.order_id == effective_order_id)

            paid_payments = Decimal(
                str(
                    self.db.query(func.coalesce(func.sum(Payment.amount), Decimal("0.00")))
                    .filter(
                        Payment.tenant_id == tenant_id,
                        or_(*pay_conds),
                        Payment.status.in_(["completed", "success", "paid"]),
                    )
                    .scalar()
                    or "0.00"
                )
            ).quantize(Decimal("0.01"))
            prior_redemptions = Decimal(
                str(
                    self.db.query(func.coalesce(func.sum(CreditNoteRedemption.amount_redeemed), Decimal("0.00")))
                    .filter(CreditNoteRedemption.tenant_id == tenant_id, or_(*redemp_conds))
                    .scalar()
                    or "0.00"
                )
            ).quantize(Decimal("0.01"))

            already_settled = (paid_payments + prior_redemptions).quantize(Decimal("0.01"))
            outstanding_due = max(Decimal("0.00"), (bill_total - already_settled).quantize(Decimal("0.01")))
            if outstanding_due <= Decimal("0.00"):
                raise ConflictException("Target bill has no remaining unpaid balance")
            if amt_dec > outstanding_due:
                raise AppException(
                    f"Requested redemption amount ({amt_dec:.2f}) exceeds target bill unpaid balance ({outstanding_due:.2f})",
                    status_code=422,
                )

            new_settled = (already_settled + amt_dec).quantize(Decimal("0.01"))
            is_fully_settled = new_settled + Decimal("0.01") >= bill_total
            if target_invoice is not None:
                target_invoice.status = "paid" if is_fully_settled else "partial"
            if target_order is not None:
                target_order.payment_status = "paid" if is_fully_settled else "partial"
                if paid_payments == Decimal("0.00") or not (target_order.payment_method or "").strip():
                    target_order.payment_method = "store_credit"

        new_balance = (current_balance - amt_dec).quantize(Decimal("0.01"))
        cn.balance_amount = new_balance
        if new_balance == Decimal("0.00"):
            cn.status = "redeemed"
        else:
            cn.status = "partially_redeemed"

        redemption = CreditNoteRedemption(
            tenant_id=tenant_id,
            credit_note_id=cn.id,
            invoice_id=effective_invoice_id,
            order_id=effective_order_id,
            amount_redeemed=amt_dec,
            notes=notes,
            created_by=user.id if user else None,
        )
        self.db.add(redemption)
        self.db.flush()

        AuditService(self.db).log(
            tenant_id,
            user.id if user else 0,
            "credit_note_redeemed",
            "credit_note",
            cn.id,
            {
                "credit_note_no": cn.credit_note_no,
                "amount_redeemed": str(amt_dec),
                "remaining_balance": str(new_balance),
                "status": cn.status,
                "invoice_id": effective_invoice_id,
                "order_id": effective_order_id,
            },
            commit=commit,
        )

        if commit:
            self.db.commit()
            self.db.refresh(cn)
        else:
            self.db.flush()

        return {
            "success": True,
            "credit_note_id": cn.id,
            "credit_note_no": cn.credit_note_no,
            "amount_redeemed": amt_dec,
            "remaining_balance": new_balance,
            "status": cn.status,
            "redemption_id": redemption.id,
            "message": f"Successfully redeemed Rs. {amt_dec:.2f} from credit note {cn.credit_note_no}",
        }

    def get_credit_note_thermal_receipt(
        self,
        tenant_id: int,
        credit_note_id: int,
        user: Optional[User] = None,
    ) -> dict:
        credit_note = self.get_credit_note(tenant_id, credit_note_id, user=user)
        invoice = self.get_invoice(tenant_id, credit_note.invoice_id, user=user)

        order = (
            self.db.query(Order)
            .filter(Order.id == invoice.order_id, Order.tenant_id == tenant_id)
            .first()
            if invoice and invoice.order_id
            else None
        )
        store_id = (
            (getattr(invoice, "store_id", None) if invoice else None)
            or (order.store_id if order and order.store_id else None)
        )
        store = (
            self.db.query(Store)
            .filter(Store.id == store_id, Store.tenant_id == tenant_id)
            .first()
            if store_id
            else None
        )
        customer_id = (
            credit_note.customer_id
            or (getattr(invoice, "customer_id", None) if invoice else None)
            or (order.customer_id if order else None)
        )
        customer = (
            self.db.query(Customer)
            .filter(Customer.id == customer_id, Customer.tenant_id == tenant_id)
            .first()
            if customer_id
            else None
        )
        refund = (
            self.db.query(Refund)
            .filter(Refund.id == credit_note.refund_id, Refund.tenant_id == tenant_id)
            .first()
            if credit_note.refund_id
            else None
        )

        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()

        # Resolve branding from DocumentSettings hierarchy
        from app.services.document_settings_service import DocumentSettingsService
        _cn_store_id = store.id if store else store_id
        cn_branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=_cn_store_id,
        )
        business_name = (
            (cn_branding.business_name.strip() if cn_branding.business_name else "")
            or (tenant.name.strip() if tenant and tenant.name else "")
        )
        branch_name = (
            (store.name.strip() if store and store.name else "")
            or (getattr(cn_branding, "branch_name", "") or "").strip()
        )
        store_name = branch_name or business_name or "Store"
        header_business_name = business_name or store_name
        show_branch_line = (
            branch_name
            if (business_name and branch_name and branch_name.lower() != business_name.lower())
            else None
        )

        store_address = (
            (store.address.strip() if store and store.address else "")
            or (cn_branding.address.strip() if cn_branding.address else "")
            or (tenant.address.strip() if tenant and tenant.address else "")
            or None
        )
        store_phone = (
            (store.phone.strip() if store and store.phone else "")
            or (cn_branding.phone.strip() if cn_branding.phone else "")
            or (tenant.phone.strip() if tenant and tenant.phone else "")
            or None
        )
        gstin = cn_branding.gstin if (cn_branding.show_gstin and cn_branding.gstin) else None

        cust_name = customer.name if customer else "Walk-in Customer"
        cust_phone = (customer.phone or "N/A") if customer else "N/A"
        is_expired = bool(credit_note.valid_until and credit_note.valid_until < datetime.utcnow())
        valid_until_str = credit_note.valid_until.strftime("%Y-%m-%d") if credit_note.valid_until else None
        created_str = credit_note.created_at.strftime("%Y-%m-%d %H:%M") if credit_note.created_at else ""

        bal = Decimal(
            str(credit_note.balance_amount if credit_note.balance_amount is not None else credit_note.refund_amount)
        ).quantize(Decimal("0.01"))
        raw_status = str(credit_note.status or "issued").strip().lower()
        effective_status = "expired" if (is_expired and raw_status in ("issued", "partially_redeemed")) else raw_status
        stat = effective_status.upper()

        tax_marker_unavailable, user_cn_notes = self._extract_credit_note_notes_parts(
            getattr(credit_note, "notes", None)
        )
        cn_reason = (refund.reason if refund and refund.reason else None) or None

        cn_items = self._resolve_refund_items(
            tenant_id,
            refund=refund,
            invoice=invoice,
            order=order,
            credit_note=credit_note,
        )
        (
            tax_allocation_available,
            tax_allocation_note,
            cn_cgst,
            cn_sgst,
            cn_igst,
            clear_items_on_mismatch,
        ) = self._resolve_credit_note_gst_display(
            tenant_id=tenant_id,
            credit_note=credit_note,
            invoice=invoice,
            refund=refund,
            tax_marker_unavailable=tax_marker_unavailable,
        )
        if clear_items_on_mismatch:
            cn_items = []

        tax_text_lines: list[str] = []
        if tax_allocation_available:
            if cn_cgst is not None and cn_cgst > Decimal("0.00"):
                tax_text_lines.append(f"CGST Amount   : Rs. {cn_cgst:.2f}")
            if cn_sgst is not None and cn_sgst > Decimal("0.00"):
                tax_text_lines.append(f"SGST Amount   : Rs. {cn_sgst:.2f}")
            if cn_igst is not None and cn_igst > Decimal("0.00"):
                tax_text_lines.append(f"IGST Amount   : Rs. {cn_igst:.2f}")
            if not tax_text_lines:
                tax_text_lines.append("Tax Amount    : Rs. 0.00 (0% GST)")
        else:
            tax_text_lines.append("Tax Breakup   : Unavailable")

        item_text_lines: list[str] = []
        if cn_items:
            item_text_lines.append("Returned Items:")
            for it in cn_items:
                qty_s = f"{Decimal(str(it['quantity'])):.2f}".rstrip("0").rstrip(".") or "0"
                p_nm = str(it["product_name"])[:20]
                amt_s = f"Rs. {Decimal(str(it['total_amount'])):.2f}"
                item_text_lines.append(f" {p_nm} ({qty_s}) {amt_s}"[:32])
            item_text_lines.append("-" * 32)

        sep = "=" * 32
        dashes = "-" * 32

        cn_doc_type = str(getattr(credit_note, "document_type", "gst_credit_note") or "gst_credit_note").strip().lower()
        is_redeemable_cn = bool(getattr(credit_note, "is_redeemable", False)) and cn_doc_type not in ("gst_credit_note", "non_gst_credit_note")
        doc_title_label = (
            "CREDIT NOTE VOUCHER"
            if is_redeemable_cn
            else ("CREDIT NOTE (NON-GST)" if cn_doc_type == "non_gst_credit_note" else "GST CREDIT NOTE")
        )
        bal_or_type_line = (
            f"REMAINING BAL : Rs. {bal:.2f}"
            if is_redeemable_cn
            else (
                "DOC TYPE      : NON-GST REFUND MEMO"
                if cn_doc_type == "non_gst_credit_note"
                else "DOC TYPE      : NON-REDEEMABLE TAX DOC"
            )
        )

        thermal_lines = [
            sep,
            f"{header_business_name[:32].center(32)}",
            *( [f"Branch: {show_branch_line}"[:32].center(32)] if show_branch_line else [] ),
            *( [store_address[:32].center(32)] if store_address else [] ),
            *( [f"Tel: {store_phone}"[:32].center(32)] if store_phone else [] ),
            *( [f"GSTIN: {gstin}"[:32].center(32)] if gstin else [] ),
            doc_title_label.center(32),
            sep,
            f"Credit Note No: {credit_note.credit_note_no}",
            f"Ref Invoice   : {invoice.invoice_number}",
            f"Date Issued   : {created_str}",
            *( [f"Valid Until   : {valid_until_str}"] if (is_redeemable_cn and valid_until_str) else [] ),
            f"Status        : {stat}",
            dashes,
            f"Customer      : {cust_name}",
            *( [f"Phone         : {cust_phone}"] if cust_phone != "N/A" else [] ),
            dashes,
            *item_text_lines,
            f"CREDIT AMOUNT : Rs. {credit_note.refund_amount:.2f}",
            *tax_text_lines,
            dashes,
            bal_or_type_line,
            *( [f"Reason        : {cn_reason}"] if cn_reason else [] ),
            *( [f"Notes         : {user_cn_notes}"] if (user_cn_notes and user_cn_notes != cn_reason) else [] ),
            sep,
            "Customer Signature: ____________".center(32),
            "Authorized Signature: __________".center(32),
            *( [str(cn_branding.footer_text)[:32].center(32)] if cn_branding.footer_text else [] ),
            sep,
        ]
        thermal_text = "\n".join(thermal_lines)

        return {
            "credit_note_id": credit_note.id,
            "credit_note_no": credit_note.credit_note_no,
            "document_type": getattr(credit_note, "document_type", None) or "gst_credit_note",
            "is_redeemable": is_redeemable_cn,
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "refund_amount": credit_note.refund_amount,
            "balance_amount": bal,
            "tax_allocation_available": tax_allocation_available,
            "tax_allocation_note": tax_allocation_note,
            "cgst_amount": cn_cgst,
            "sgst_amount": cn_sgst,
            "igst_amount": cn_igst,
            "status": credit_note.status or "issued",
            "effective_status": effective_status,
            "is_expired": is_expired,
            "customer_name": cust_name,
            "customer_phone": cust_phone,
            "business_name": header_business_name,
            "branch_name": branch_name or None,
            "store_name": store_name,
            "store_address": store_address,
            "store_phone": store_phone,
            "gstin": gstin,
            "reason": cn_reason,
            "notes": user_cn_notes,
            "items": cn_items,
            "valid_until": valid_until_str,
            "created_at": credit_note.created_at,
            "thermal_text": thermal_text,
            "logo_url": cn_branding.logo_url,
            "footer_text": cn_branding.footer_text,
            "terms_and_conditions": cn_branding.terms_and_conditions,
        }

    def _generate_credit_note_thermal_image(self, ctx: Dict[str, Any]) -> bytes:
        from PIL import Image, ImageDraw

        width = 576  # Standard 80mm printable width at 203 DPI
        max_canvas_height = 2400

        img = Image.new("RGB", (width, max_canvas_height), color=(255, 255, 255))
        draw = ImageDraw.Draw(img)

        from app.utils.thermal_printer import load_thermal_pil_fonts
        _fonts, _ = load_thermal_pil_fonts(
            {
                "title": (22, True),
                "head": (17, True),
                "bold": (14, True),
                "regular": (14, False),
                "small": (12, False),
                "big": (18, True),
            }
        )
        font_title = _fonts["title"]
        font_head = _fonts["head"]
        font_bold = _fonts["bold"]
        font_regular = _fonts["regular"]
        font_small = _fonts["small"]
        font_big = _fonts["big"]

        y = 22

        def _wrap_text(text_str: str, font_obj, max_w: int) -> list[str]:
            words = text_str.split()
            if not words:
                return [""]
            lines: list[str] = []
            current = ""
            for word in words:
                candidate = f"{current} {word}".strip() if current else word
                c_bbox = draw.textbbox((0, 0), candidate, font=font_obj)
                if (c_bbox[2] - c_bbox[0]) <= max_w:
                    current = candidate
                else:
                    if current:
                        lines.append(current)
                        current = ""
                    w_bbox = draw.textbbox((0, 0), word, font=font_obj)
                    if (w_bbox[2] - w_bbox[0]) <= max_w:
                        current = word
                    else:
                        chunk = ""
                        for ch in word:
                            t_bbox = draw.textbbox((0, 0), chunk + ch, font=font_obj)
                            if (t_bbox[2] - t_bbox[0]) <= max_w or not chunk:
                                chunk += ch
                            else:
                                lines.append(chunk)
                                chunk = ch
                        current = chunk
            if current:
                lines.append(current)
            return lines or [text_str]

        def draw_centered_wrapped(txt: str, font_obj, fill_rgb=(0, 0, 0), pad_y: int = 6) -> None:
            nonlocal y
            for line_txt in _wrap_text(txt, font_obj, width - 48):
                tb = draw.textbbox((0, 0), line_txt, font=font_obj)
                draw.text(((width - (tb[2] - tb[0])) // 2, y), line_txt, font=font_obj, fill=fill_rgb)
                y += max(18, (tb[3] - tb[1]) + pad_y)

        # Logo rendering from DocumentSettings
        logo_url = ctx.get("logo_url")
        if logo_url:
            try:
                logo_file = self._find_logo_file(logo_url)
                if logo_file and logo_file.is_file():
                    raw_logo = Image.open(str(logo_file))
                    if raw_logo.mode in ("RGBA", "LA") or (raw_logo.mode == "P" and "transparency" in raw_logo.info):
                        rgba = raw_logo.convert("RGBA")
                        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                        flat = Image.alpha_composite(bg, rgba).convert("RGB")
                    else:
                        flat = raw_logo.convert("RGB")
                    max_w, max_h = 240.0, 55.0
                    aspect = flat.width / float(flat.height)
                    if (max_w / aspect) <= max_h:
                        logo_draw_w = int(max_w)
                        logo_draw_h = int(max_w / aspect)
                    else:
                        logo_draw_h = int(max_h)
                        logo_draw_w = int(max_h * aspect)
                    logo_img = flat.resize((logo_draw_w, logo_draw_h), Image.LANCZOS)
                    logo_x = (width - logo_draw_w) // 2
                    img.paste(logo_img, (logo_x, y))
                    y += logo_draw_h + 8
            except Exception:
                pass

        # Business & Branch Header centered with wrapping
        biz_txt = str(ctx.get("business_name") or ctx.get("store_name") or "STORE").upper()
        draw_centered_wrapped(biz_txt, font_title, fill_rgb=(0, 0, 0), pad_y=8)

        branch_name = str(ctx.get("branch_name") or "").strip()
        if branch_name and branch_name.upper() != biz_txt:
            draw_centered_wrapped(f"Branch: {branch_name}", font_bold, fill_rgb=(20, 20, 20), pad_y=6)

        if ctx.get("store_address"):
            draw_centered_wrapped(str(ctx["store_address"]), font_small, fill_rgb=(30, 30, 30), pad_y=5)
        if ctx.get("store_phone"):
            draw_centered_wrapped(f"Tel: {ctx['store_phone']}", font_small, fill_rgb=(30, 30, 30), pad_y=5)
        if ctx.get("gstin"):
            draw_centered_wrapped(f"GSTIN: {ctx['gstin']}", font_small, fill_rgb=(20, 20, 20), pad_y=5)

        y += 4
        cn_doc_t = str(ctx.get("document_type") or "gst_credit_note").strip().lower()
        cn_title_txt = (
            "CREDIT NOTE VOUCHER"
            if ctx.get("is_redeemable")
            else ("CREDIT NOTE (NON-GST)" if cn_doc_t == "non_gst_credit_note" else "GST CREDIT NOTE")
        )
        draw_centered_wrapped(cn_title_txt, font_head, fill_rgb=(30, 64, 175), pad_y=6)

        def draw_dashed_line(draw_ctx, cur_y, w):
            for x in range(20, w - 20, 10):
                draw_ctx.line([(x, cur_y), (x + 5, cur_y)], fill=(40, 40, 40), width=1)

        draw_dashed_line(draw, y, width)
        y += 14

        def draw_kv(label: str, val: str, font_l=font_regular, font_r=font_bold, fill_l=(25, 25, 25), fill_r=(0, 0, 0)):
            nonlocal y
            val_str = str(val or "")
            l_bbox = draw.textbbox((0, 0), label, font=font_l)
            l_w = l_bbox[2] - l_bbox[0]
            l_h = l_bbox[3] - l_bbox[1]
            max_val_w = max(140, width - 24 - (24 + l_w + 18))
            lines = _wrap_text(val_str, font_r, max_val_w)

            draw.text((24, y), label, font=font_l, fill=fill_l)
            line_y = y
            total_lines_h = 0
            for line_txt in lines:
                r_bbox = draw.textbbox((0, 0), line_txt, font=font_r)
                r_w = r_bbox[2] - r_bbox[0]
                r_h = r_bbox[3] - r_bbox[1]
                draw.text((width - 24 - r_w, line_y), line_txt, font=font_r, fill=fill_r)
                step = max(20, r_h + 6)
                line_y += step
                total_lines_h += step
            y += max(26, max(l_h + 10, total_lines_h + 6))

        # Voucher Details
        draw_kv("Credit Note No", str(ctx.get("credit_note_no", "")))
        draw_kv("Ref Invoice No", str(ctx.get("invoice_number", "")))
        created_at = ctx.get("created_at")
        dt_str = created_at.strftime("%Y-%m-%d %H:%M") if isinstance(created_at, datetime) else str(created_at or "")
        draw_kv("Date Issued", dt_str)
        if ctx.get("valid_until"):
            draw_kv("Valid Until", str(ctx["valid_until"]))
        status_val = str(ctx.get("effective_status") or ctx.get("status") or "ISSUED").upper()
        status_fill = (
            (22, 101, 52)
            if status_val in ("ISSUED", "ACTIVE")
            else ((180, 83, 9) if status_val == "PARTIALLY_REDEEMED" else (185, 28, 28))
        )
        draw_kv("Status", status_val, fill_r=status_fill)

        y += 6
        draw_dashed_line(draw, y, width)
        y += 14

        # Customer Details
        draw_kv("Customer", str(ctx.get("customer_name") or "Walk-in Customer"))
        if ctx.get("customer_phone") and str(ctx.get("customer_phone")) != "N/A":
            draw_kv("Phone", str(ctx["customer_phone"]))

        items = ctx.get("items") or []
        if items:
            y += 6
            draw_dashed_line(draw, y, width)
            y += 14
            draw.text((24, y), "RETURNED ITEMS", font=font_bold, fill=(0, 0, 0))
            y += 24
            for it in items:
                qty_dec = Decimal(str(it.get("quantity") or 0))
                rate_dec = Decimal(str(it.get("unit_price") or 0))
                amt_dec = Decimal(str(it.get("total_amount") or 0))
                qty_lbl = f"{qty_dec:.2f}".rstrip("0").rstrip(".") or "0"
                draw_kv(str(it.get("product_name") or "Item")[:24], f"{qty_lbl} x {rate_dec:.2f} = Rs. {amt_dec:.2f}", font_l=font_small, font_r=font_bold)

        y += 6
        draw_dashed_line(draw, y, width)
        y += 14

        # Credit Amount Highlight Box
        tot_box_top = y
        draw.rectangle([(20, tot_box_top), (width - 20, tot_box_top + 42)], fill=(239, 246, 255), outline=(59, 130, 246), width=2)
        draw.text((32, tot_box_top + 11), "CREDIT AMOUNT", font=font_bold, fill=(30, 64, 175))
        amt_str = f"Rs. {Decimal(str(ctx.get('refund_amount', 0))):.2f}"
        amt_bbox = draw.textbbox((0, 0), amt_str, font=font_big)
        amt_w = amt_bbox[2] - amt_bbox[0]
        draw.text((width - 32 - amt_w, tot_box_top + 10), amt_str, font=font_big, fill=(30, 64, 175))
        y += 56

        if ctx.get("tax_allocation_available"):
            cgst_d = Decimal(str(ctx.get("cgst_amount") or 0))
            sgst_d = Decimal(str(ctx.get("sgst_amount") or 0))
            igst_d = Decimal(str(ctx.get("igst_amount") or 0))
            if cgst_d > 0:
                draw_kv("CGST", f"Rs. {cgst_d:.2f}", font_l=font_small, font_r=font_small)
            if sgst_d > 0:
                draw_kv("SGST", f"Rs. {sgst_d:.2f}", font_l=font_small, font_r=font_small)
            if igst_d > 0:
                draw_kv("IGST", f"Rs. {igst_d:.2f}", font_l=font_small, font_r=font_small)
            if cgst_d == 0 and sgst_d == 0 and igst_d == 0:
                draw_kv("Tax Breakup", "Rs. 0.00 (0% GST)", font_l=font_small, font_r=font_small)
        else:
            draw_kv("Tax Breakup", "Unavailable", font_l=font_small, font_r=font_small, fill_r=(100, 100, 100))

        if ctx.get("is_redeemable"):
            bal_str = f"Rs. {Decimal(str(ctx.get('balance_amount', ctx.get('refund_amount', 0)))):.2f}"
            draw_kv("REMAINING BALANCE", bal_str, font_l=font_bold, font_r=font_bold, fill_l=(0, 0, 0), fill_r=(22, 101, 52))
        else:
            doc_type_lbl = (
                "Non-Redeemable Refund Memo"
                if str(ctx.get("document_type") or "").lower() == "non_gst_credit_note"
                else "Non-Redeemable GST Tax Doc"
            )
            draw_kv("DOCUMENT TYPE", doc_type_lbl, font_l=font_small, font_r=font_small, fill_l=(25, 25, 25), fill_r=(30, 64, 175))

        if ctx.get("reason") or ctx.get("notes"):
            y += 4
            draw_dashed_line(draw, y, width)
            y += 12
            if ctx.get("reason"):
                draw_kv("Reason", str(ctx["reason"]), font_r=font_regular)
            if ctx.get("notes") and str(ctx["notes"]) != str(ctx.get("reason") or ""):
                draw_kv("Notes", str(ctx["notes"]), font_r=font_regular)

        y += 6
        draw_dashed_line(draw, y, width)
        y += 18

        draw.text((24, y), "Customer Signature: ____________", font=font_small, fill=(20, 20, 20))
        y += 22
        draw.text((24, y), "Authorized Signature: __________", font=font_small, fill=(20, 20, 20))
        y += 28
        if ctx.get("footer_text"):
            draw_centered_wrapped(str(ctx["footer_text"]), font_small, fill_rgb=(30, 30, 30), pad_y=6)
        else:
            y += 6

        final_height = min(max_canvas_height, y + 16)
        final_img = img.crop((0, 0, width, final_height))
        draw_final = ImageDraw.Draw(final_img)
        draw_final.rectangle([(6, 6), (width - 7, final_height - 7)], outline=(90, 90, 90), width=1)

        buf = io.BytesIO()
        final_img.save(buf, format="PNG")
        return buf.getvalue()

    def _generate_credit_note_thermal_html(self, ctx: Dict[str, Any], auto_print: bool = False) -> str:
        created_at = ctx.get("created_at")
        dt_str = created_at.strftime("%Y-%m-%d %H:%M") if isinstance(created_at, datetime) else str(created_at or "")
        status_str = str(ctx.get("effective_status") or ctx.get("status") or "ISSUED").upper()
        amt_str = f"{Decimal(str(ctx.get('refund_amount', 0))):.2f}"
        bal_str = f"{Decimal(str(ctx.get('balance_amount', ctx.get('refund_amount', 0)))):.2f}"
        auto_print_script = "<script>window.onload = function() { window.print(); };</script>" if auto_print else ""

        biz_name = str(ctx.get("business_name") or ctx.get("store_name") or "Store")
        branch_name = str(ctx.get("branch_name") or "").strip()
        branch_html = (
            f'<div class="store-sub" style="font-weight:700;color:#111827;">Branch: {html.escape(branch_name)}</div>'
            if (branch_name and branch_name.lower() != biz_name.lower())
            else ""
        )
        store_addr_html = f'<div class="store-sub">{html.escape(str(ctx["store_address"]))}</div>' if ctx.get("store_address") else ""
        store_phone_html = f'<div class="store-sub">Tel: {html.escape(str(ctx["store_phone"]))}</div>' if ctx.get("store_phone") else ""
        gstin_html = f'<div class="store-sub">GSTIN: {html.escape(str(ctx["gstin"]))}</div>' if ctx.get("gstin") else ""
        valid_until_html = f'<div class="row"><span class="lbl">Valid Until</span><span class="val">{html.escape(str(ctx["valid_until"]))}</span></div>' if ctx.get("valid_until") else ""
        phone_html = f'<div class="row"><span class="lbl">Phone</span><span class="val">{html.escape(str(ctx["customer_phone"]))}</span></div>' if (ctx.get("customer_phone") and ctx.get("customer_phone") != "N/A") else ""
        reason_html = f'<div class="row"><span class="lbl">Reason</span><span class="val">{html.escape(str(ctx["reason"]))}</span></div>' if ctx.get("reason") else ""
        notes_html = (
            f'<div class="row"><span class="lbl">Notes</span><span class="val">{html.escape(str(ctx["notes"]))}</span></div>'
            if (ctx.get("notes") and str(ctx["notes"]) != str(ctx.get("reason") or ""))
            else ""
        )
        footer_html = (
            f'<div class="center store-sub" style="margin-top: 12px;">{html.escape(str(ctx["footer_text"]))}</div>'
            if ctx.get("footer_text")
            else ""
        )

        items = ctx.get("items") or []
        items_html = ""
        if items:
            rows = []
            for it in items:
                qty_s = f"{Decimal(str(it.get('quantity') or 0)):.2f}".rstrip("0").rstrip(".") or "0"
                rate_s = f"{Decimal(str(it.get('unit_price') or 0)):.2f}"
                tot_s = f"{Decimal(str(it.get('total_amount') or 0)):.2f}"
                rows.append(
                    f'<div class="row"><span class="lbl">{html.escape(str(it.get("product_name") or "Item"))} ({qty_s}x{rate_s})</span>'
                    f'<span class="val">Rs. {tot_s}</span></div>'
                )
            items_html = '<div class="divider"></div><div class="lbl" style="font-weight:700;margin-bottom:4px;">RETURNED ITEMS</div>' + "".join(rows)

        if ctx.get("tax_allocation_available"):
            tax_parts = []
            for lbl, key in (("CGST", "cgst_amount"), ("SGST", "sgst_amount"), ("IGST", "igst_amount")):
                val_d = Decimal(str(ctx.get(key) or 0))
                if val_d > 0:
                    tax_parts.append(f'<div class="row"><span class="lbl">{lbl}</span><span class="val">Rs. {val_d:.2f}</span></div>')
            if not tax_parts:
                tax_parts.append('<div class="row"><span class="lbl">Tax Breakup</span><span class="val">Rs. 0.00 (0% GST)</span></div>')
            tax_html = "".join(tax_parts)
        else:
            tax_html = '<div class="row"><span class="lbl">Tax Breakup</span><span class="val">Unavailable</span></div>'

        status_color = (
            "#166534"
            if status_str in ("ISSUED", "ACTIVE")
            else ("#b45309" if status_str == "PARTIALLY_REDEEMED" else "#b91c1c")
        )

        logo_html = ""
        logo_url = ctx.get("logo_url")
        if logo_url:
            logo_file = self._find_logo_file(logo_url)
            if logo_file and logo_file.is_file():
                try:
                    import base64
                    ext = logo_file.suffix.lower().replace(".", "")
                    mime = "image/png" if ext == "png" else "image/jpeg"
                    with open(logo_file, "rb") as _f:
                        b64_data = base64.b64encode(_f.read()).decode("utf-8")
                    logo_html = f'<div style="text-align: center; margin-bottom: 8px;"><img src="data:{mime};base64,{b64_data}" alt="Logo" style="max-height: 50px; max-width: 180px; object-fit: contain; " /></div>'
                except Exception:
                    logo_html = f'<div style="text-align: center; margin-bottom: 8px;"><img src="{logo_url}" alt="Logo" style="max-height: 50px; max-width: 180px; object-fit: contain; " /></div>'
            else:
                logo_html = f'<div style="text-align: center; margin-bottom: 8px;"><img src="{logo_url}" alt="Logo" style="max-height: 50px; max-width: 180px; object-fit: contain; " /></div>'

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Credit Note Voucher {html.escape(str(ctx.get('credit_note_no')))}</title>
<style>
  body {{
    font-family: 'Courier New', Courier, monospace, system-ui;
    background-color: #f3f4f6;
    margin: 0;
    padding: 20px;
    display: flex;
    justify-content: center;
  }}
  .ticket {{
    width: 320px;
    background: #ffffff;
    border: 1px solid #d1d5db;
    padding: 16px 14px;
    font-size: 13px;
    color: #000000;
    line-height: 1.35;
  }}
  .center {{ text-align: center; }}
  .store-title {{ font-size: 16px; font-weight: bold; text-transform: uppercase; margin-bottom: 2px; }}
  .store-sub {{ font-size: 11px; color: #374151; }}
  .doc-title {{
    font-size: 14px;
    font-weight: bold;
    color: #1e40af;
    margin: 8px 0 4px 0;
    letter-spacing: 0.5px;
  }}
  .divider {{
    border-top: 1px dashed #4b5563;
    margin: 8px 0;
  }}
  .row {{
    display: flex;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 3px;
  }}
  .lbl {{ color: #1f2937; flex-shrink: 0; }}
  .val {{ font-weight: 600; text-align: right; word-break: break-word; }}
  .val-status {{
    color: {status_color};
    font-weight: bold;
  }}
  .highlight-box {{
    background: #eff6ff;
    border: 1px solid #3b82f6;
    padding: 8px 10px;
    margin: 8px 0;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }}
  .hl-title {{ font-size: 12px; font-weight: bold; color: #1e40af; }}
  .hl-val {{ font-size: 16px; font-weight: bold; color: #1e40af; }}
  .sig {{
    font-size: 11px;
    color: #1f2937;
    margin: 10px 0 4px 0;
  }}
  @media print {{
    body {{ background: transparent; padding: 0; }}
    .ticket {{ border: none; width: 100%; padding: 0; }}
  }}
</style>
{auto_print_script}
</head>
<body>
<div class="ticket">
  <div class="center">
    {logo_html}
    <div class="store-title">{html.escape(biz_name)}</div>
    {branch_html}
    {store_addr_html}
    {store_phone_html}
    {gstin_html}
    <div class="doc-title">{'CREDIT NOTE VOUCHER' if ctx.get('is_redeemable') else ('CREDIT NOTE (NON-GST)' if str(ctx.get('document_type') or '').lower() == 'non_gst_credit_note' else 'GST CREDIT NOTE')}</div>
  </div>

  <div class="divider"></div>

  <div class="row"><span class="lbl">Credit Note No</span><span class="val">{html.escape(str(ctx.get('credit_note_no')))}</span></div>
  <div class="row"><span class="lbl">Ref Invoice</span><span class="val">{html.escape(str(ctx.get('invoice_number')))}</span></div>
  <div class="row"><span class="lbl">Date Issued</span><span class="val">{html.escape(dt_str)}</span></div>
  {valid_until_html}
  <div class="row"><span class="lbl">Status</span><span class="val val-status">{html.escape(status_str)}</span></div>

  <div class="divider"></div>

  <div class="row"><span class="lbl">Customer</span><span class="val">{html.escape(str(ctx.get('customer_name') or 'Walk-in Customer'))}</span></div>
  {phone_html}
  {items_html}

  <div class="divider"></div>

  <div class="highlight-box">
    <span class="hl-title">CREDIT AMOUNT</span>
    <span class="hl-val">Rs. {amt_str}</span>
  </div>
  {tax_html}
  {f'<div class="row"><span class="lbl" style="font-weight: bold; color: #111;">REMAINING BALANCE</span><span class="val" style="color: #166534; font-size: 14px;">Rs. {bal_str}</span></div>' if ctx.get('is_redeemable') else '<div class="row"><span class="lbl" style="font-weight: bold; color: #111;">DOCUMENT TYPE</span><span class="val" style="color: #1e40af; font-size: 12px;">Non-Redeemable GST Tax Document</span></div>'}
  {reason_html}
  {notes_html}

  <div class="divider"></div>

  <div class="sig">Customer Signature: __________________</div>
  <div class="sig">Authorized Signature: ________________</div>
  {footer_html}
</div>
</body>
</html>"""

    def _generate_credit_note_thermal_pdf(self, ctx: Dict[str, Any]) -> bytes:
        from PIL import Image
        from reportlab.lib import colors
        from reportlab.lib.utils import ImageReader, simpleSplit
        from reportlab.pdfgen import canvas
        from app.utils.thermal_printer import register_reportlab_thermal_fonts

        page_width = 80.0 / 25.4 * 72.0  # 226.77pt crisp 80mm thermal roll
        margin = 14.0
        content_w = page_width - 2.0 * margin

        curr_sym = "₹"
        reg_font, bold_font, has_curr = register_reportlab_thermal_fonts(require_char=curr_sym)
        curr = "₹" if has_curr else "Rs. "

        logo_reader = None
        logo_dims = (0.0, 0.0)
        logo_url = ctx.get("logo_url")
        if logo_url:
            try:
                logo_file = self._find_logo_file(logo_url)
                if logo_file and logo_file.is_file():
                    raw_logo = Image.open(str(logo_file))
                    if raw_logo.mode in ("RGBA", "LA") or (raw_logo.mode == "P" and "transparency" in raw_logo.info):
                        rgba = raw_logo.convert("RGBA")
                        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                        flat = Image.alpha_composite(bg, rgba).convert("RGB")
                    else:
                        flat = raw_logo.convert("RGB")
                    max_w, max_h = 96.0, 28.0
                    aspect = flat.width / float(flat.height or 1)
                    if (max_w / aspect) <= max_h:
                        lw, lh = max_w, max_w / aspect
                    else:
                        lh, lw = max_h, max_h * aspect
                    lbuf = io.BytesIO()
                    flat.save(lbuf, format="PNG")
                    lbuf.seek(0)
                    logo_reader = ImageReader(lbuf)
                    logo_dims = (lw, lh)
            except Exception:
                logo_reader = None

        biz_name = str(ctx.get("business_name") or ctx.get("store_name") or "Store").strip()
        branch_name = str(ctx.get("branch_name") or "").strip()
        show_branch = branch_name if (branch_name and branch_name.lower() != biz_name.lower()) else None
        status_val = str(ctx.get("effective_status") or ctx.get("status") or "ISSUED").strip().upper()
        created_at = ctx.get("created_at")
        dt_str = created_at.strftime("%d-%m-%Y %H:%M") if isinstance(created_at, datetime) else str(created_at or "")

        def _draw_pass(c: canvas.Canvas, start_y: float) -> float:
            y = start_y

            def draw_center(text: str, fnt: str, sz: float, step: float = 9.0, fill=colors.black) -> None:
                nonlocal y
                for line in (simpleSplit(text, fnt, sz, content_w) or [text]):
                    c.setFont(fnt, sz)
                    c.setFillColor(fill)
                    c.drawCentredString(page_width / 2.0, y, line)
                    y -= step

            def draw_dashed(gap_after: float = 7.0) -> None:
                nonlocal y
                c.saveState()
                c.setStrokeColor(colors.black)
                c.setLineWidth(0.75)
                c.setDash(2.6, 2.0)
                c.line(margin, y, page_width - margin, y)
                c.restoreState()
                y -= gap_after

            def draw_kv(label: str, val: str, fl: str = reg_font, fr: str = bold_font, sz: float = 7.0, step: float = 9.5) -> None:
                nonlocal y
                lbl_s = str(label or "")
                val_s = str(val or "")
                c.setFont(fl, sz)
                c.setFillColor(colors.black)
                lbl_w = c.stringWidth(lbl_s, fl, sz)
                c.drawString(margin, y, lbl_s)
                avail_w = max(55.0, content_w - lbl_w - 8.0)
                v_lines = simpleSplit(val_s, fr, sz, avail_w) or [val_s]
                c.setFont(fr, sz)
                for idx_l, v_ln in enumerate(v_lines):
                    c.drawRightString(page_width - margin, y - (idx_l * step), v_ln)
                y -= max(step, len(v_lines) * step) + 1.5

            if logo_reader is not None:
                lw, lh = logo_dims
                c.drawImage(logo_reader, (page_width - lw) / 2.0, y - lh, width=lw, height=lh)
                y -= lh + 8.0

            draw_center(biz_name.upper(), bold_font, 9.5, step=11.0)
            if show_branch:
                draw_center(f"Branch: {show_branch}", bold_font, 7.5, step=9.5)
            if ctx.get("store_address"):
                draw_center(str(ctx["store_address"]), reg_font, 6.5, step=8.2)
            if ctx.get("store_phone"):
                draw_center(f"Tel: {ctx['store_phone']}", reg_font, 6.5, step=8.2)
            if ctx.get("gstin"):
                draw_center(f"GSTIN: {ctx['gstin']}", reg_font, 6.5, step=8.2)

            y -= 2.0
            draw_center(
                "CREDIT NOTE VOUCHER"
                if ctx.get("is_redeemable")
                else ("CREDIT NOTE (NON-GST)" if str(ctx.get("document_type") or "").lower() == "non_gst_credit_note" else "GST CREDIT NOTE"),
                bold_font,
                8.2,
                step=10.5,
            )
            draw_dashed(8.0)

            draw_kv("Credit Note No", str(ctx.get("credit_note_no") or ""))
            draw_kv("Ref Invoice", str(ctx.get("invoice_number") or ""))
            draw_kv("Date Issued", dt_str)
            if ctx.get("is_redeemable") and ctx.get("valid_until"):
                draw_kv("Valid Until", str(ctx["valid_until"]))
            draw_kv("Status", status_val)

            draw_dashed(8.0)
            draw_kv("Customer", str(ctx.get("customer_name") or "Walk-in Customer"))
            if ctx.get("customer_phone") and str(ctx.get("customer_phone")) != "N/A":
                draw_kv("Phone", str(ctx["customer_phone"]))

            items = ctx.get("items") or []
            if items:
                draw_dashed(8.0)
                c.setFont(bold_font, 7.0)
                c.setFillColor(colors.black)
                c.drawString(margin, y, "RETURNED ITEMS")
                y -= 10.0
                for it in items:
                    p_name = str(it.get("product_name") or "Item")
                    qty_dec = Decimal(str(it.get("quantity") or 0))
                    rate_dec = Decimal(str(it.get("unit_price") or 0))
                    tot_dec = Decimal(str(it.get("total_amount") or 0))
                    qty_s = f"{qty_dec:.2f}".rstrip("0").rstrip(".") or "0"
                    c.setFont(reg_font, 6.8)
                    for nm_ln in (simpleSplit(p_name, reg_font, 6.8, content_w) or [p_name]):
                        c.drawString(margin, y, nm_ln)
                        y -= 8.5
                    draw_kv(f"  {qty_s} x {curr}{rate_dec:.2f}", f"{curr}{tot_dec:.2f}", sz=6.8, step=8.8)

            draw_dashed(8.0)
            y -= 2.0
            box_h = 18.0
            c.saveState()
            c.setStrokeColor(colors.black)
            c.setLineWidth(1.0)
            c.rect(margin, y - box_h + 4.0, content_w, box_h, fill=0, stroke=1)
            c.setFont(bold_font, 8.0)
            c.setFillColor(colors.black)
            c.drawString(margin + 5.0, y - 9.0, "CREDIT AMOUNT")
            tot_amt_str = f"{curr}{Decimal(str(ctx.get('refund_amount', 0))):.2f}"
            c.drawRightString(page_width - margin - 5.0, y - 9.0, tot_amt_str)
            c.restoreState()
            y -= (box_h + 5.0)

            if ctx.get("tax_allocation_available"):
                cgst_d = Decimal(str(ctx.get("cgst_amount") or 0))
                sgst_d = Decimal(str(ctx.get("sgst_amount") or 0))
                igst_d = Decimal(str(ctx.get("igst_amount") or 0))
                if cgst_d > 0:
                    draw_kv("CGST", f"{curr}{cgst_d:.2f}", fl=reg_font, fr=reg_font, sz=6.8, step=8.8)
                if sgst_d > 0:
                    draw_kv("SGST", f"{curr}{sgst_d:.2f}", fl=reg_font, fr=reg_font, sz=6.8, step=8.8)
                if igst_d > 0:
                    draw_kv("IGST", f"{curr}{igst_d:.2f}", fl=reg_font, fr=reg_font, sz=6.8, step=8.8)
                if cgst_d == 0 and sgst_d == 0 and igst_d == 0:
                    draw_kv("Tax Breakup", f"{curr}0.00 (0% GST)", fl=reg_font, fr=reg_font, sz=6.8, step=8.8)
            else:
                draw_kv("Tax Breakup", "Unavailable", fl=reg_font, fr=reg_font, sz=6.8, step=8.8)

            if ctx.get("is_redeemable"):
                bal_d = Decimal(str(ctx.get("balance_amount", ctx.get("refund_amount", 0))))
                draw_kv("REMAINING BALANCE", f"{curr}{bal_d:.2f}", fl=bold_font, fr=bold_font, sz=7.2, step=9.5)
            else:
                doc_lbl = (
                    "Non-Redeemable Refund Memo"
                    if str(ctx.get("document_type") or "").lower() == "non_gst_credit_note"
                    else "Non-Redeemable GST Tax Doc"
                )
                draw_kv("DOCUMENT TYPE", doc_lbl, fl=reg_font, fr=bold_font, sz=6.8, step=8.8)

            if ctx.get("reason") or ctx.get("notes"):
                draw_dashed(8.0)
                if ctx.get("reason"):
                    draw_kv("Reason", str(ctx["reason"]), fr=reg_font, sz=6.8, step=8.8)
                if ctx.get("notes") and str(ctx["notes"]) != str(ctx.get("reason") or ""):
                    draw_kv("Notes", str(ctx["notes"]), fr=reg_font, sz=6.8, step=8.8)

            draw_dashed(10.0)
            c.setFont(reg_font, 6.6)
            c.setFillColor(colors.black)
            c.drawString(margin, y, "Customer Signature: ____________________")
            y -= 10.0
            c.drawString(margin, y, "Authorized Signature: __________________")
            y -= 12.0

            if ctx.get("footer_text"):
                draw_center(str(ctx["footer_text"]), reg_font, 6.4, step=8.0)

            return y

        top_pad = 14.0
        bottom_pad = 8.0
        m_buf = io.BytesIO()
        m_canvas = canvas.Canvas(m_buf, pagesize=(page_width, 1200.0))
        end_y = _draw_pass(m_canvas, 0.0)
        page_height = max(140.0, top_pad + abs(end_y) + bottom_pad)

        out_buf = io.BytesIO()
        c = canvas.Canvas(out_buf, pagesize=(page_width, page_height), pageCompression=0)
        _draw_pass(c, page_height - top_pad)
        c.showPage()
        c.save()
        out_buf.seek(0)
        return out_buf.getvalue()

    def export_credit_note_thermal(
        self,
        user: User,
        credit_note_id: int,
        mode: Any = "preview",
        request: Optional[Any] = None,
    ) -> Response:
        data = self.get_credit_note_thermal_receipt(user.tenant_id, credit_note_id, user=user)
        mode_val = str(getattr(mode, "value", mode) or "preview").lower().strip()

        # Check if caller wants JSON (e.g. Accept: application/json without explicit query param)
        if request is not None and hasattr(request, "query_params") and hasattr(request, "headers"):
            if "mode" not in request.query_params and "application/json" in request.headers.get("accept", ""):
                mode_val = "json"

        cn_no = data.get("credit_note_no", f"CN-{credit_note_id}")

        # 1. Preview mode (Default) -> Visual 80mm receipt PNG rendered directly in Swagger UI
        if mode_val == CreditNoteThermalMode.preview.value:
            img_bytes = self._generate_credit_note_thermal_image(data)
            return Response(
                content=img_bytes,
                media_type="image/png",
                headers={
                    "Content-Disposition": f"inline; filename=credit_note_{cn_no}_thermal.png",
                    "X-CreditNote-Print-Type": "80mm-PNG-Preview",
                },
            )

        # 2. View mode -> Inline styled HTML page with auto-print dialog
        if mode_val == CreditNoteThermalMode.view.value:
            html_content = self._generate_credit_note_thermal_html(data, auto_print=True)
            return HTMLResponse(
                content=html_content,
                status_code=200,
                headers={"Content-Disposition": f"inline; filename=credit_note_{cn_no}_thermal.html"},
            )

        # 3. Download mode -> ESC/POS text file attachment download
        if mode_val == CreditNoteThermalMode.download.value:
            text_payload = data["thermal_text"]
            return Response(
                content=text_payload.encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f"attachment; filename=credit_note_{cn_no}_thermal.txt",
                    "X-CreditNote-Print-Type": "ESC/POS",
                },
            )

        # 4. PDF mode -> 80mm Thermal Receipt PDF download
        if mode_val == CreditNoteThermalMode.pdf.value:
            pdf_bytes = self._generate_credit_note_thermal_pdf(data)
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f"attachment; filename=credit_note_{cn_no}_thermal.pdf",
                    "X-CreditNote-Print-Type": "80mm-PDF",
                },
            )

        # 5. HTML mode -> Styled raw HTML layout
        if mode_val == CreditNoteThermalMode.html.value:
            html_content = self._generate_credit_note_thermal_html(data, auto_print=False)
            return HTMLResponse(
                content=html_content,
                status_code=200,
                headers={"Content-Disposition": f"inline; filename=credit_note_{cn_no}_thermal.html"},
            )

        # 6. JSON mode -> Structured JSON payload
        if mode_val == CreditNoteThermalMode.json.value:
            html_content = self._generate_credit_note_thermal_html(data, auto_print=False)
            resp = CreditNoteThermalResponse(
                success=True,
                message="Credit note thermal voucher generated successfully",
                credit_note_id=data["credit_note_id"],
                credit_note_no=data["credit_note_no"],
                invoice_id=data["invoice_id"],
                invoice_number=data["invoice_number"],
                refund_amount=data["refund_amount"],
                balance_amount=data["balance_amount"],
                status=data["status"],
                customer_name=data["customer_name"],
                customer_phone=data["customer_phone"],
                store_name=data["store_name"],
                valid_until=data["valid_until"],
                created_at=data["created_at"],
                thermal_text=data["thermal_text"],
                html=html_content,
            )
            return JSONResponse(content=resp.model_dump(mode="json"))

        # 7. Text mode -> Raw ESC/POS text stream
        if mode_val == CreditNoteThermalMode.text.value:
            return Response(
                content=data["thermal_text"].encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f"inline; filename=credit_note_{cn_no}_thermal.txt",
                    "X-CreditNote-Print-Type": "ESC/POS",
                },
            )

        raise AppException(f"Unsupported delivery mode: '{mode_val}'")
    def get_invoice_by_number(
        self,
        tenant_id: int,
        invoice_number: str,
        user: Optional[User] = None,
        system_context: bool = False,
    ) -> Invoice:
        inv_num = invoice_number.strip() if invoice_number else ""
        if not inv_num:
            raise AppException("Invoice number cannot be empty")

        invoice = (
            self.db.query(Invoice)
            .options(
                selectinload(Invoice.items).joinedload(InvoiceItem.product),
                selectinload(Invoice.items).joinedload(InvoiceItem.variant_rel),
                selectinload(Invoice.payments),
            )
            .filter(
                Invoice.tenant_id == tenant_id,
                Invoice.invoice_number == inv_num,
            )
            .first()
        )
        if not invoice:
            raise NotFoundException(f"Invoice '{inv_num}' not found")

        if not system_context and user is not None:
            enforce_single_store_access(
                self.db,
                user,
                invoice.store_id,
                cross_store_msg="Access denied: store staff cannot access other stores' invoices",
                not_found_msg=f"Invoice '{inv_num}' not found",
            )

        return invoice

    def void_invoice(
        self,
        tenant_id: int,
        invoice_id: int,
        reason: Optional[str] = None,
        user: Optional[User] = None,
    ) -> Invoice:
        self.get_invoice(
            tenant_id,
            invoice_id,
            user=user,
        )

        from app.models.invoice_item_return import InvoiceItemReturn
        from app.models.inventory import Inventory
        from app.models.order_item import OrderItem
        from app.models.order_item_batch_allocation import OrderItemBatchAllocation
        from app.schemas.inventory import StockInRequest

        try:
            order, invoice = self._lock_order_then_invoice(tenant_id, invoice_id)

            if invoice.status in ["void", "cancelled"]:
                raise ConflictException(f"Invoice {invoice.invoice_number} is already {invoice.status}")

            if invoice.credit_notes or invoice.refunds:
                raise ConflictException("Cannot void invoice with existing refunds or credit notes; process via refunds")

            from app.models.customer import WalletTransaction
            pmt_cond = (
                or_(Payment.invoice_id == invoice.id, Payment.order_id == invoice.order_id)
                if invoice.order_id is not None
                else (Payment.invoice_id == invoice.id)
            )
            has_wallet_payment = (
                self.db.query(Payment.id)
                .filter(
                    Payment.tenant_id == tenant_id,
                    pmt_cond,
                    func.lower(Payment.payment_method) == "wallet",
                    Payment.status.in_(["completed", "success", "paid"]),
                )
                .first()
            )
            wtx_cond = (
                or_(WalletTransaction.invoice_id == invoice.id, WalletTransaction.order_id == invoice.order_id)
                if invoice.order_id is not None
                else (WalletTransaction.invoice_id == invoice.id)
            )
            has_wallet_tx = (
                self.db.query(WalletTransaction.id)
                .filter(
                    WalletTransaction.tenant_id == tenant_id,
                    wtx_cond,
                    WalletTransaction.transaction_type == "DEBIT",
                )
                .first()
            )
            if has_wallet_payment or has_wallet_tx:
                raise ConflictException("Cannot void invoice with completed wallet payments; process via refunds")

            existing_returns = (
                self.db.query(InvoiceItemReturn)
                .filter(InvoiceItemReturn.invoice_id == invoice.id)
                .first()
            )
            if existing_returns:
                raise ConflictException("Cannot void invoice with existing item returns")

            claimed = (
                self.db.query(Invoice)
                .filter(
                    Invoice.id == invoice.id,
                    Invoice.tenant_id == tenant_id,
                    Invoice.status.notin_(["void", "cancelled"]),
                )
                .update({Invoice.status: "cancelled"}, synchronize_session=False)
            )
            if claimed == 0:
                raise ConflictException(f"Invoice {invoice.invoice_number} is already cancelled")

            store_id = invoice.store_id or (order.store_id if order else None)
            if not store_id:
                raise AppException("Invoice has no associated store")

            sorted_product_ids = sorted({int(it.product_id) for it in invoice.items})
            prod_map: dict[int, Product] = {}
            if sorted_product_ids:
                # Global lock order: Order -> Invoice -> Product -> Canonical Inventory -> Allocations/Batches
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
                        Inventory.store_id == store_id,
                        Inventory.product_id.in_(sorted_product_ids),
                        Inventory.batch_id.is_(None),
                    )
                    .order_by(Inventory.store_id.asc(), Inventory.product_id.asc(), Inventory.id.asc())
                    .with_for_update()
                    .all()
                )

            inv_svc = InventoryService(self.db)
            alloc_svc = BatchAllocationService(self.db, user=user)
            matched_order_item_ids: set[int] = set()
            sorted_items = sorted(
                invoice.items,
                key=lambda it: (store_id, it.product_id, getattr(it, "variant_id", None) or 0, it.id),
            )

            for item in sorted_items:
                order_item = None
                if order:
                    oi_query = self.db.query(OrderItem).filter(
                        OrderItem.order_id == order.id,
                        OrderItem.product_id == item.product_id,
                    )
                    item_variant_id = getattr(item, "variant_id", None)
                    if item_variant_id is not None:
                        oi_query = oi_query.filter(OrderItem.variant_id == item_variant_id)
                    else:
                        oi_query = oi_query.filter(OrderItem.variant_id.is_(None))
                    if matched_order_item_ids:
                        oi_query = oi_query.filter(~OrderItem.id.in_(matched_order_item_ids))
                    order_item = oi_query.order_by(OrderItem.id.asc()).with_for_update().first()
                    if order_item:
                        matched_order_item_ids.add(order_item.id)

                batch_allocs = []
                if order_item:
                    batch_allocs = (
                        self.db.query(OrderItemBatchAllocation)
                        .filter(OrderItemBatchAllocation.order_item_id == order_item.id)
                        .order_by(OrderItemBatchAllocation.id.asc())
                        .with_for_update()
                        .all()
                    )

                restored_via_batch = False
                if batch_allocs:
                    unreturned_qty = sum(
                        (
                            max(Decimal("0"), a.quantity - (getattr(a, "returned_quantity", None) or Decimal("0")))
                            for a in batch_allocs
                        ),
                        Decimal("0"),
                    )
                    restore_qty = min(Decimal(str(item.quantity)), unreturned_qty)
                    if restore_qty > Decimal("0"):
                        alloc_svc.restore_batch_allocation(
                            tenant_id=tenant_id,
                            store_id=store_id,
                            order_item_id=order_item.id,
                            quantity_to_restore=restore_qty,
                            condition="sellable",
                            reference_id=invoice.id,
                            reference_type="INVOICE_VOID",
                            notes=reason or f"Restored from voided invoice {invoice.invoice_number}",
                            commit=False,
                        )
                    restored_via_batch = True

                if not restored_via_batch:
                    item_qty = Decimal(str(item.quantity or 0))
                    prod = prod_map.get(item.product_id)
                    if item_qty > Decimal("0") and prod is not None:
                        is_batch_tracked = bool(getattr(prod, "track_batch", False))
                        if is_batch_tracked:
                            raise ConflictException(
                                f"Cannot safely void invoice #{invoice.invoice_number}: batch-tracked product "
                                f"#{item.product_id} has no batch allocation records."
                            )
                        inv_svc.stock_in(
                            tenant_id,
                            StockInRequest(
                                store_id=store_id,
                                product_id=item.product_id,
                                quantity=1,
                                notes=reason or f"Voided invoice {invoice.invoice_number}",
                            ),
                            quantity_override=item_qty,
                            commit=False,
                            movement_type=StockMovementType.RETURN.value,
                            reference_id=invoice.id,
                            reference_type="INVOICE_VOID",
                            created_by=user.id if user else None,
                        )

            if order:
                order.status = "cancelled"
                order.payment_status = "cancelled"

            payments = (
                self.db.query(Payment)
                .filter(
                    Payment.tenant_id == tenant_id,
                    or_(
                        Payment.invoice_id == invoice.id,
                        Payment.order_id == invoice.order_id,
                    ),
                )
                .all()
            )
            for p in payments:
                p.status = "cancelled"

            invoice.status = "cancelled"

            AuditService(self.db).log(
                tenant_id,
                user.id if user else 0,
                "invoice_voided",
                "invoice",
                invoice.id,
                {
                    "invoice_number": invoice.invoice_number,
                    "reason": reason or "Voided at counter",
                    "total_amount": str(invoice.total_amount),
                },
            )

            self.db.commit()
            self.db.refresh(invoice)
            return invoice
        except OperationalError as exc:
            self.db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            self.db.rollback()
            raise

    def update_invoice_customer(
        self,
        tenant_id: int,
        user_id: int,
        invoice_id: int,
        customer_id: Optional[int] = None,
        user: Optional[User] = None,
    ) -> Invoice:
        invoice = self.get_invoice(tenant_id, invoice_id, user=user)
        if (invoice.status or "").strip().lower() in ("cancelled", "void"):
            raise AppException("Cannot modify customer on a cancelled/void invoice", status_code=422)

        order = (
            self.db.query(Order)
            .filter(Order.id == invoice.order_id, Order.tenant_id == tenant_id)
            .first()
        )
        if not order:
            raise NotFoundException("Linked order not found for invoice")

        customer = None
        if customer_id is not None:
            from app.services.customer_service import CustomerService
            customer = CustomerService(self.db).get_customer(
                tenant_id,
                customer_id,
                user=user,
                store_id=invoice.store_id,
            )

        previous_customer_id = order.customer_id
        order.customer_id = customer.id if customer else None
        invoice.is_b2b = bool(customer and getattr(customer, "gstin", None))

        AuditService(self.db).log(
            tenant_id,
            user_id,
            "invoice_customer_updated",
            "invoice",
            invoice.id,
            {
                "invoice_number": invoice.invoice_number,
                "previous_customer_id": previous_customer_id,
                "customer_id": order.customer_id,
                "is_b2b": invoice.is_b2b,
            },
        )

        self.db.commit()
        return (
            self.db.query(Invoice)
            .options(
                selectinload(Invoice.items).joinedload(InvoiceItem.product),
                selectinload(Invoice.items).joinedload(InvoiceItem.variant_rel),
                selectinload(Invoice.payments),
            )
            .filter(Invoice.id == invoice.id)
            .first()
            or invoice
        )
