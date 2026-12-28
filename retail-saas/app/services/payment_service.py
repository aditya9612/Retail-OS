from datetime import date, datetime
from decimal import Decimal
import base64
import hashlib
import hmac
import io
import json
import re
from urllib.parse import urlencode

import qrcode

from fastapi import HTTPException, status
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import ConflictException
from app.core.logger import logger
from app.core.security import enforce_single_store_access, resolve_authorized_store_id, resolve_effective_store_id
from app.models.order import Order
from app.models.store import Store
from app.models.payment import (
    Payment,
    PaymentGateway,
    PaymentSplit,
    PaymentWebhookLog,
    Settlement,
)
settings = get_settings()

from app.repositories.payment_repo import (
    create_gateway,
    create_payment_split,
    delete_gateway,
    get_gateway,
    get_payment_by_transaction_id,
    get_payment_split,
    list_gateways,
    list_payment_splits,
    resolve_gateway_credentials,
    update_gateway,
    verify_payment,
)
from app.schemas.payment import (
    PaymentCreate,
    PaymentGatewayCreate,
    PaymentGatewayUpdate,
    PaymentSplitCreate,
    PaymentVerify,
    SettlementCreate,
    PaymentWebhookLogCreate,
    PaymentWebhookRequest,
)


class PaymentService:
    def __init__(self, db: Session, tenant_id: int):
        self.db = db
        self.tenant_id = tenant_id

    def _enforce_order_store(self, user, order: Order | None, not_found_msg: str = "Payment not found"):
        if user is None:
            return
        enforce_single_store_access(
            self.db,
            user,
            order.store_id if order else None,
            cross_store_msg="Access denied: payment belongs to another store",
            not_found_msg=not_found_msg,
        )

    def _enforce_payment_store(self, user, payment: Payment | None, not_found_msg: str = "Payment not found"):
        if user is None or payment is None:
            return
        order = None
        if getattr(payment, "order_id", None) is not None:
            order = (
                self.db.query(Order)
                .filter(Order.id == payment.order_id, Order.tenant_id == self.tenant_id)
                .first()
            )
        self._enforce_order_store(user, order, not_found_msg=not_found_msg)

    @staticmethod
    def _normalize_optional_tx_id(value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned if cleaned else None

    def record_payment(self, data: PaymentCreate, user=None):
        order_read = (
            self.db.query(Order)
            .filter(
                Order.id == data.order_id,
                Order.tenant_id == self.tenant_id,
            )
            .first()
        )

        if order_read is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )
        self._enforce_order_store(user, order_read, not_found_msg="Order not found")

        if data.amount < Decimal("1.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment amount must be at least 1.00",
            )

        tx_clean = self._normalize_optional_tx_id(data.transaction_id)

        if data.payment_method == "cash" and tx_clean:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cash payment must not contain a transaction ID",
            )

        if data.payment_method not in ("cash", "wallet") and not tx_clean:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Transaction ID is required for non-cash payments",
            )

        if data.payment_method == "wallet" and not order_read.customer_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Registered customer is required for wallet payments",
            )

        if data.payment_method == "upi" and tx_clean:
            if tx_clean.upper().startswith("CASH"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="UPI payment transaction ID cannot start with 'CASH'",
                )

        from app.services.inventory_service import InventoryService

        payment_timestamp = datetime.now()
        try:
            with self.db.begin_nested():
                order = (
                    self.db.query(Order)
                    .populate_existing()
                    .filter(
                        Order.id == data.order_id,
                        Order.tenant_id == self.tenant_id,
                    )
                    .with_for_update()
                    .first()
                )
                if order is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Order not found",
                    )
                if (order.status or "").strip().lower() in ("cancelled", "canceled"):
                    raise ConflictException(
                        f"Cannot record payment for cancelled order #{order.order_number}"
                    )

                if tx_clean:
                    existing = get_payment_by_transaction_id(
                        self.db,
                        self.tenant_id,
                        tx_clean,
                        for_update=True,
                    )
                    if existing is not None:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Transaction ID already exists",
                        )

                from app.models.credit_note_redemption import CreditNoteRedemption
                from app.models.invoice import Invoice

                order_total = Decimal(str(order.total_amount))
                completed_amount = (
                    self.db.query(func.coalesce(func.sum(Payment.amount), Decimal("0.00")))
                    .filter(
                        Payment.tenant_id == self.tenant_id,
                        Payment.order_id == data.order_id,
                        Payment.status.in_(["completed", "success"]),
                    )
                    .scalar()
                )
                order_inv = (
                    self.db.query(Invoice.id)
                    .filter(Invoice.order_id == data.order_id, Invoice.tenant_id == self.tenant_id)
                    .first()
                )
                redemp_filter = (
                    or_(
                        CreditNoteRedemption.order_id == data.order_id,
                        CreditNoteRedemption.invoice_id == order_inv.id,
                    )
                    if order_inv
                    else (CreditNoteRedemption.order_id == data.order_id)
                )
                cn_redeemed_amount = (
                    self.db.query(func.coalesce(func.sum(CreditNoteRedemption.amount_redeemed), Decimal("0.00")))
                    .filter(CreditNoteRedemption.tenant_id == self.tenant_id, redemp_filter)
                    .scalar()
                )
                completed_amount = Decimal(str(completed_amount or "0.00")) + Decimal(str(cn_redeemed_amount or "0.00"))
                remaining_balance = order_total - completed_amount

                if remaining_balance <= Decimal("0.00"):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Order has already been fully paid",
                    )

                if data.amount > remaining_balance:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Payment amount ({data.amount}) cannot exceed remaining order balance ({remaining_balance})",
                    )

                if data.payment_method == "wallet":
                    if not order.customer_id:
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="Registered customer is required for wallet payments",
                        )
                    import uuid
                    from app.services.customer_service import CustomerService
                    wlt_ref = tx_clean or f"PAY-ORD-{order.id}-{uuid.uuid4().hex[:8]}"
                    tx_clean = tx_clean or wlt_ref
                    CustomerService(self.db).apply_wallet_debit(
                        tenant_id=self.tenant_id,
                        customer_id=order.customer_id,
                        amount=data.amount,
                        reference_no=wlt_ref,
                        remarks=f"Order payment #{order.order_number}",
                        invoice_id=order_inv.id if order_inv else None,
                        order_id=order.id,
                        commit=False,
                        enforce_store_access=False,
                    )

                payment = Payment(
                    tenant_id=self.tenant_id,
                    order_id=data.order_id,
                    payment_method=data.payment_method,
                    status="completed",
                    amount=data.amount,
                    transaction_id=tx_clean,
                    paid_at=payment_timestamp,
                    created_at=payment_timestamp,
                )

                if completed_amount + data.amount >= order_total:
                    order.payment_status = "paid"
                else:
                    order.payment_status = "partial"

                self.db.add(payment)
                self.db.flush()

            self.db.commit()
            self.db.refresh(payment)
        except IntegrityError:
            self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment could not be created because the transaction already exists",
            )
        except OperationalError as exc:
            self.db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            self.db.rollback()
            raise

        if data.payment_method in ("qr", "upi"):
            effective_upi = getattr(settings, "SAAS_UPI_VPA", "merchant@upi") or "merchant@upi"
            store_name = "Retail Store"
            if order.store_id:
                st = self.db.query(Store).filter(Store.id == order.store_id).first()
                if st and st.name:
                    store_name = st.name

            params = {
                "pa": effective_upi,
                "pn": store_name,
                "am": f"{payment.amount:.2f}",
                "cu": "INR",
                "tn": payment.transaction_id or f"Order {payment.order_id}",
            }
            upi_payload = "upi://pay?" + urlencode(params)
            qr_bytes = self.generate_qr_image_bytes(upi_payload)
            payment.qr_payload = upi_payload
            payment.qr_code_base64 = base64.b64encode(qr_bytes).decode("utf-8")

        return payment

    def get_payment(self, payment_id: int, user=None):
        payment = (
            self.db.query(Payment)
            .filter(
                Payment.id == payment_id,
                Payment.tenant_id == self.tenant_id,
            )
            .first()
        )
        self._enforce_payment_store(user, payment, not_found_msg="Payment not found")
        return payment

    def _build_payment_list_query(
        self,
        order_id=None,
        invoice_id=None,
        customer_id=None,
        status=None,
        method=None,
        store_id=None,
        date_from=None,
        date_to=None,
        search=None,
        user=None,
    ):
        from app.models.invoice import Invoice
        from app.utils.pagination import escape_like, normalize_date_bounds

        if date_from is not None and date_to is not None:
            df_cmp = date_from.replace(tzinfo=None) if getattr(date_from, "tzinfo", None) is not None else date_from
            dt_cmp = date_to.replace(tzinfo=None) if getattr(date_to, "tzinfo", None) is not None else date_to
            if df_cmp > dt_cmp:
                raise HTTPException(
                    status_code=422,
                    detail="date_from must be earlier than or equal to date_to",
                )

        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view payments for another store",
            )
            if user is not None
            else store_id
        )
        query = self.db.query(Payment).filter(
            Payment.tenant_id == self.tenant_id
        )
        search_clean = search.strip() if isinstance(search, str) and search.strip() else None

        if effective_store_id is not None or search_clean is not None:
            query = query.outerjoin(Order, Payment.order_id == Order.id)

        if effective_store_id is not None:
            query = query.filter(Order.store_id == effective_store_id)

        if order_id is not None:
            order = (
                self.db.query(Order)
                .filter(
                    Order.id == order_id,
                    Order.tenant_id == self.tenant_id,
                )
                .first()
            )

            if order is None:
                raise HTTPException(
                    status_code=404,
                    detail="Order not found",
                )
            self._enforce_order_store(user, order, not_found_msg="Order not found")

            query = query.filter(Payment.order_id == order_id)

        if invoice_id is not None:
            query = query.filter(Payment.invoice_id == invoice_id)

        if customer_id is not None:
            query = query.filter(Payment.customer_id == customer_id)

        if status is not None:
            normalized_status = str(status).strip().lower()
            if normalized_status == "success":
                normalized_status = "completed"
            query = query.filter(Payment.status == normalized_status)

        if method is not None:
            normalized_method = str(method).strip().lower()
            query = query.filter(Payment.payment_method == normalized_method)

        start_dt, end_dt = normalize_date_bounds(date_from, date_to)
        if start_dt is not None:
            query = query.filter(Payment.created_at >= start_dt)

        if end_dt is not None:
            query = query.filter(Payment.created_at <= end_dt)

        if search_clean is not None:
            pattern = f"%{escape_like(search_clean)}%"
            query = query.outerjoin(Invoice, Payment.invoice_id == Invoice.id).filter(
                or_(
                    Payment.transaction_id.ilike(pattern, escape="\\"),
                    Payment.gateway_transaction_id.ilike(pattern, escape="\\"),
                    Order.order_number.ilike(pattern, escape="\\"),
                    Invoice.invoice_number.ilike(pattern, escape="\\"),
                )
            )

        return query.order_by(Payment.id.desc()), effective_store_id

    def list_payments(
        self,
        order_id=None,
        invoice_id=None,
        customer_id=None,
        status=None,
        method=None,
        store_id=None,
        date_from=None,
        date_to=None,
        search=None,
        page=None,
        page_size=None,
        user=None,
    ):
        from app.utils.pagination import paginate_query

        query, _ = self._build_payment_list_query(
            order_id=order_id,
            invoice_id=invoice_id,
            customer_id=customer_id,
            status=status,
            method=method,
            store_id=store_id,
            date_from=date_from,
            date_to=date_to,
            search=search,
            user=user,
        )
        if page is not None or page_size is not None:
            items, _, _, _, _ = paginate_query(query, page=page, page_size=page_size)
            return items
        return query.all()

    def list_payments_with_counts(
        self,
        order_id=None,
        invoice_id=None,
        customer_id=None,
        status=None,
        method=None,
        store_id=None,
        date_from=None,
        date_to=None,
        search=None,
        page=None,
        page_size=None,
        user=None,
    ) -> dict:
        from app.utils.pagination import count_by_status, paginate_query

        query, effective_store_id = self._build_payment_list_query(
            order_id=order_id,
            invoice_id=invoice_id,
            customer_id=customer_id,
            status=status,
            method=method,
            store_id=store_id,
            date_from=date_from,
            date_to=date_to,
            search=search,
            user=user,
        )
        payments, total, eff_page, eff_size, total_pages = paginate_query(
            query,
            page=page,
            page_size=page_size,
        )
        counts = count_by_status(
            self.db,
            Payment,
            self.tenant_id,
            Payment.status,
            statuses=("completed", "pending", "failed", "refunded"),
            extra_filters=[Order.store_id == effective_store_id] if effective_store_id is not None else None,
            joins=[(Order, Payment.order_id == Order.id)] if effective_store_id is not None else None,
        )
        return {
            "success": True,
            "message": "Payments retrieved successfully" if payments else "No payments found",
            "items": payments,
            "total": total,
            "page": eff_page,
            "page_size": eff_size,
            "total_pages": total_pages,
            "counts": counts,
        }

    def refund_payment(self, payment_id: int, user=None):
        if user is not None:
            from app.core.security import user_has_permission
            if not (user_has_permission(user, "payments:refund", self.db) or user_has_permission(user, "billing:refund", self.db)):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Permission denied: payments:refund or billing:refund required",
                )
        payment = self.get_payment(payment_id, user=user)

        if payment is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment not found",
            )

        if payment.status == "refunded":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment is already refunded",
            )

        if payment.status != "completed":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only completed payments can be refunded",
            )

        payment.status = "refunded"

        self.db.commit()
        self.db.refresh(payment)

        return payment

    def payment_history(self, status=None, method=None, store_id=None, user=None):
        return self.list_payments(
            status=status,
            method=method,
            store_id=store_id,
            user=user,
        )

    def resolve_store_upi_config(
        self,
        store_id: int | None,
        explicit_upi_id: str | None = None,
    ) -> tuple[str, str, Store | None]:
        """Resolve store-level UPI VPA and payee name with WhatsAppSetting and SaaS fallback."""
        store = None
        if store_id:
            store = (
                self.db.query(Store)
                .filter(Store.id == store_id, Store.tenant_id == self.tenant_id)
                .first()
            )

        payee_name = "Retail Store"
        effective_upi = (explicit_upi_id or "").strip()

        if store:
            if getattr(store, "upi_payee_name", None) and store.upi_payee_name.strip():
                payee_name = store.upi_payee_name.strip()
            elif store.name:
                payee_name = store.name

            if not effective_upi and getattr(store, "upi_id", None):
                effective_upi = store.upi_id.strip()

        if not effective_upi and store_id:
            from app.models.whatsapp import WhatsAppSetting
            wa_cfg = (
                self.db.query(WhatsAppSetting)
                .filter(
                    WhatsAppSetting.tenant_id == self.tenant_id,
                    WhatsAppSetting.store_id == store_id,
                )
                .first()
            )
            if wa_cfg:
                if getattr(wa_cfg, "upi_vpa", None) and wa_cfg.upi_vpa.strip():
                    effective_upi = wa_cfg.upi_vpa.strip()
                if (
                    payee_name == (store.name if store else "Retail Store")
                    and getattr(wa_cfg, "upi_payee_name", None)
                    and wa_cfg.upi_payee_name.strip()
                ):
                    payee_name = wa_cfg.upi_payee_name.strip()

        if not effective_upi:
            effective_upi = getattr(settings, "SAAS_UPI_VPA", "merchant@upi") or "merchant@upi"

        if not re.fullmatch(
            r"^[A-Za-z0-9][A-Za-z0-9._-]{1,100}@[A-Za-z0-9][A-Za-z0-9.-]{1,100}$",
            effective_upi,
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid UPI ID",
            )

        return effective_upi, payee_name, store

    def generate_store_qr_preview(
        self,
        store_id: int,
        amount: Decimal,
        upi_id: str | None = None,
        note: str | None = None,
    ) -> dict:
        """Generate dynamic store-wise UPI QR preview from Store UPI config and payable amount."""
        store = (
            self.db.query(Store)
            .filter(Store.id == store_id, Store.tenant_id == self.tenant_id, Store.is_active.is_(True))
            .first()
        )
        if not store:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Store not found or inactive",
            )

        qr_amount = Decimal(str(amount)).quantize(Decimal("0.01"))
        if qr_amount < Decimal("1.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="QR payment amount must be at least 1.00",
            )

        effective_upi, payee_name, _ = self.resolve_store_upi_config(store_id, upi_id)
        txn_note = (note or "").strip() or f"POS Bill {store.code or store.name}"

        params = {
            "pa": effective_upi,
            "pn": payee_name,
            "am": f"{qr_amount:.2f}",
            "cu": "INR",
            "tn": txn_note,
        }
        upi_payload = "upi://pay?" + urlencode(params)
        qr_bytes = self.generate_qr_image_bytes(upi_payload)

        return {
            "store_id": store.id,
            "store_name": store.name,
            "upi_id": effective_upi,
            "payee_name": payee_name,
            "amount": float(qr_amount),
            "qr_payload": upi_payload,
            "qr_code_base64": base64.b64encode(qr_bytes).decode("utf-8"),
        }

    def generate_qr_payload(
        self,
        order_id,
        upi_id=None,
        amount=None,
        user=None,
    ):
        order = (
            self.db.query(Order)
            .filter(
                Order.id == order_id,
                Order.tenant_id == self.tenant_id,
            )
            .first()
        )

        if order is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )
        self._enforce_order_store(user, order, not_found_msg="Order not found")

        # 1. Determine effective UPI ID (explicit -> Store.upi_id -> store WhatsAppSetting -> SAAS_UPI_VPA)
        effective_upi, store_name, _ = self.resolve_store_upi_config(
            getattr(order, "store_id", None),
            upi_id,
        )

        # 2. Auto-detect payment from Create Payment (POST /payments) if amount not explicitly specified
        matched_payment = None
        if amount is not None:
            qr_amount = Decimal(str(amount))
        else:
            # Look for payment created for this order
            # Prioritize 'qr' or 'upi' payment, or the latest payment created for this order
            matched_payment = (
                self.db.query(Payment)
                .filter(
                    Payment.order_id == order_id,
                    Payment.tenant_id == self.tenant_id,
                    Payment.payment_method.in_(["qr", "upi"]),
                )
                .order_by(Payment.id.desc())
                .first()
            )
            if not matched_payment:
                matched_payment = (
                    self.db.query(Payment)
                    .filter(
                        Payment.order_id == order_id,
                        Payment.tenant_id == self.tenant_id,
                    )
                    .order_by(Payment.id.desc())
                    .first()
                )

            if matched_payment and matched_payment.amount is not None:
                qr_amount = Decimal(str(matched_payment.amount))
            else:
                qr_amount = Decimal(str(order.total_amount))

        if qr_amount < Decimal("1.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="QR payment amount must be at least 1.00",
            )

        # 3. Transaction note: use transaction_id from created payment if present
        txn_note = f"Order {order_id}"
        if matched_payment and matched_payment.transaction_id:
            txn_note = f"{matched_payment.transaction_id}"

        # 4. Build UPI params with resolved store payee name (Store.upi_payee_name / Store.name)
        params = {
            "pa": effective_upi,
            "pn": store_name,
            "am": f"{qr_amount:.2f}",
            "cu": "INR",
            "tn": txn_note,
        }

        upi_payload = "upi://pay?" + urlencode(params)
        qr_bytes = self.generate_qr_image_bytes(upi_payload)

        res = {
            "order_id": order_id,
            "store_id": getattr(order, "store_id", None),
            "payee_name": store_name,
            "upi_id": effective_upi,
            "amount": qr_amount,
            "qr_payload": upi_payload,
            "qr_code_base64": base64.b64encode(qr_bytes).decode("utf-8"),
        }
        if matched_payment:
            res["payment_id"] = matched_payment.id
            res["payment_method"] = matched_payment.payment_method
            res["payment_status"] = matched_payment.status
            res["transaction_id"] = matched_payment.transaction_id

        return res

    def generate_qr_image_bytes(self, upi_payload: str) -> bytes:
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=4,
        )
        qr.add_data(upi_payload)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def verify_payment_service(
        self,
        payment_id,
        data: PaymentVerify,
        user=None,
    ):
        payment = self.get_payment(payment_id, user=user)

        if payment is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment not found",
            )

        transaction_id = data.transaction_id.strip()

        if not transaction_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Transaction ID is required",
            )

        gateway_response = data.gateway_response.strip()

        if not gateway_response:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Gateway response is required",
            )

        existing = get_payment_by_transaction_id(
            self.db,
            self.tenant_id,
            transaction_id,
        )

        if existing is not None and existing.id != payment.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Transaction ID already belongs to another payment",
            )

        order_id = payment.order_id
        from app.services.inventory_service import InventoryService

        try:
            with self.db.begin_nested():
                # Strict global lock order: Order -> Payment
                order = None
                if order_id is not None:
                    order = (
                        self.db.query(Order)
                        .filter(
                            Order.id == order_id,
                            Order.tenant_id == self.tenant_id,
                        )
                        .with_for_update()
                        .first()
                    )

                locked_payment = (
                    self.db.query(Payment)
                    .filter(
                        Payment.id == payment_id,
                        Payment.tenant_id == self.tenant_id,
                    )
                    .with_for_update()
                    .first()
                )
                if locked_payment is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Payment not found",
                    )

                cur_pay_status = (locked_payment.status or "pending").strip().lower()
                if cur_pay_status in ("completed", "cancelled", "canceled", "refunded"):
                    raise ConflictException(
                        f"Payment is already '{cur_pay_status}' and cannot be re-verified"
                    )

                if order is not None and (order.status or "").strip().lower() in ("cancelled", "canceled"):
                    raise ConflictException(
                        f"Cannot verify payment for cancelled order #{order.order_number}"
                    )

                dup_in_tx = get_payment_by_transaction_id(
                    self.db,
                    self.tenant_id,
                    transaction_id,
                    exclude_payment_id=payment_id,
                    for_update=True,
                )
                if dup_in_tx is not None:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Transaction ID already belongs to another payment",
                    )

                claimed_payment = (
                    self.db.query(Payment)
                    .filter(
                        Payment.id == payment_id,
                        Payment.tenant_id == self.tenant_id,
                        func.lower(func.coalesce(Payment.status, "pending")).notin_(
                            ["completed", "cancelled", "canceled", "refunded"]
                        ),
                    )
                    .update({Payment.status: "verifying"}, synchronize_session=False)
                )
                if claimed_payment == 0:
                    raise ConflictException(
                        "Payment verification conflict: payment status was already modified"
                    )

                result = verify_payment(
                    self.db,
                    self.tenant_id,
                    payment_id,
                    data,
                    commit=False,
                )
                if result is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Payment not found",
                    )

                result_status = (
                    result.status.value if hasattr(result.status, "value") else str(result.status)
                ).strip().lower()
                if result_status == "completed":
                    result.paid_at = result.paid_at or datetime.utcnow()
                    if order is not None:
                        cur_order_status = (order.status or "").strip().lower()
                        if cur_order_status in ("cancelled", "canceled"):
                            raise ConflictException(
                                f"Cannot confirm cancelled order #{order.order_number}"
                            )
                        if cur_order_status in ("pending", "pending_payment"):
                            claimed_order = (
                                self.db.query(Order)
                                .filter(
                                    Order.id == order.id,
                                    Order.tenant_id == self.tenant_id,
                                    func.lower(func.coalesce(Order.status, "")).in_(
                                        ["pending", "pending_payment"]
                                    ),
                                )
                                .update(
                                    {
                                        Order.status: "confirmed",
                                        Order.payment_status: "paid",
                                    },
                                    synchronize_session=False,
                                )
                            )
                            if claimed_order == 0:
                                raise ConflictException(
                                    f"Order #{order.order_number} status changed concurrently during payment verification"
                                )
                            order.status = "confirmed"
                            order.payment_status = "paid"
                        elif (order.payment_status or "").strip().lower() != "paid":
                            order.payment_status = "paid"
                elif result_status in ("failed", "cancelled") and order is not None:
                    if (order.payment_status or "").strip().lower() != "paid":
                        order.payment_status = result_status

                self.db.flush()
            self.db.commit()
            self.db.refresh(result)
            return result
        except IntegrityError:
            self.db.rollback()
            raise ConflictException(
                "Transaction ID already belongs to another payment"
            )
        except OperationalError as exc:
            self.db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            self.db.rollback()
            raise

    def create_payment_split(
        self,
        data: PaymentSplitCreate,
        user=None,
    ):
        payment = (
            self.db.query(Payment)
            .filter(
                Payment.id == data.transaction_id,
                Payment.tenant_id == self.tenant_id,
            )
            .first()
        )

        if payment is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment not found",
            )
        self._enforce_payment_store(user, payment, not_found_msg="Payment not found")

        existing_method = (
            self.db.query(PaymentSplit)
            .filter(
                PaymentSplit.transaction_id == payment.id,
                PaymentSplit.payment_method == data.payment_method,
            )
            .first()
        )

        if existing_method is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment method already exists in this split",
            )

        existing_total = (
            self.db.query(PaymentSplit)
            .filter(
                PaymentSplit.transaction_id == payment.id,
            )
            .all()
        )

        split_total = sum(
            (
                Decimal(str(item.amount))
                for item in existing_total
            ),
            Decimal("0.00"),
        )

        if split_total + data.amount > Decimal(str(payment.amount)):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Split payment total cannot exceed payment amount",
            )

        if data.amount < Decimal("1.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Split payment amount must be at least 1.00",
            )

        try:
            result = create_payment_split(
                self.db,
                self.tenant_id,
                data,
            )
        except IntegrityError:
            self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment split could not be created",
            )

        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment not found",
            )

        return result

    def list_payment_splits(self, transaction_id=None, store_id=None, user=None):
        if transaction_id is not None:
            payment = (
                self.db.query(Payment)
                .filter(
                    Payment.id == transaction_id,
                    Payment.tenant_id == self.tenant_id,
                )
                .first()
            )

            if payment is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Payment not found",
                )
            self._enforce_payment_store(user, payment, not_found_msg="Payment not found")

            return (
                self.db.query(PaymentSplit)
                .filter(
                    PaymentSplit.transaction_id == transaction_id,
                )
                .order_by(PaymentSplit.id.desc())
                .all()
            )

        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view payment splits for another store",
                not_found_msg="Store not found",
            )
            if user is not None
            else store_id
        )
        if effective_store_id is not None:
            return (
                self.db.query(PaymentSplit)
                .join(Payment, Payment.id == PaymentSplit.payment_id)
                .join(Order, Payment.order_id == Order.id)
                .filter(
                    Payment.tenant_id == self.tenant_id,
                    Order.store_id == effective_store_id,
                )
                .order_by(PaymentSplit.id.desc())
                .all()
            )

        return list_payment_splits(
            self.db,
            self.tenant_id,
        )

    def get_payment_split(self, split_id, user=None):
        result = get_payment_split(
            self.db,
            self.tenant_id,
            split_id,
        )

        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment split not found",
            )
        if user is not None:
            payment_id = getattr(result, "payment_id", None) or getattr(result, "transaction_id", None)
            if payment_id is not None:
                payment = (
                    self.db.query(Payment)
                    .filter(Payment.id == payment_id, Payment.tenant_id == self.tenant_id)
                    .first()
                )
                self._enforce_payment_store(user, payment, not_found_msg="Payment split not found")

        return result

    def create_settlement(
        self,
        data: SettlementCreate,
        user=None,
        store_id: int | None = None,
    ):
        requested_store_id = store_id if store_id is not None else getattr(data, "store_id", None)
        effective_store_id = (
            resolve_authorized_store_id(
                self.db,
                user,
                requested_store_id,
                allow_tenant_default=False,
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create settlement for another store",
            )
            if user is not None
            else requested_store_id
        )

        gateway = get_gateway(
            self.db,
            self.tenant_id,
            data.gateway_id,
        )

        if gateway is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment gateway not found",
            )
        if effective_store_id is not None and gateway.store_id is not None and gateway.store_id != effective_store_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment gateway not found",
            )
        if effective_store_id is None and gateway.store_id is not None:
            effective_store_id = gateway.store_id

        existing = (
            self.db.query(Settlement)
            .filter(
                Settlement.tenant_id == self.tenant_id,
                Settlement.reference_no == data.reference_no,
            )
            .first()
        )

        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Settlement reference number already exists",
            )

        if data.total_amount < Decimal("1.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Settlement amount must be at least 1.00",
            )

        settlement = Settlement(
            tenant_id=self.tenant_id,
            store_id=effective_store_id,
            gateway_id=data.gateway_id,
            settlement_date=data.settlement_date,
            total_amount=data.total_amount,
            status=data.status,
            reference_no=data.reference_no,
            settlement_reference=data.reference_no,
            settled_at=(
                datetime.utcnow()
                if data.status == "completed"
                else None
            ),
        )

        self.db.add(settlement)

        try:
            self.db.commit()
            self.db.refresh(settlement)
        except IntegrityError:
            self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Settlement could not be created",
            )

        return settlement

    def list_settlements(
        self,
        gateway_id: int | None = None,
        status: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        page: int = 1,
        page_size: int = 50,
        store_id: int | None = None,
        user=None,
    ):
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view settlements for another store",
            )
            if user is not None
            else store_id
        )
        query = (
            self.db.query(Settlement)
            .filter(
                Settlement.tenant_id == self.tenant_id,
            )
        )
        if effective_store_id is not None:
            query = query.filter(Settlement.store_id == effective_store_id)
        if gateway_id is not None:
            query = query.filter(Settlement.gateway_id == gateway_id)
        if status is not None:
            query = query.filter(Settlement.status == status)
        if date_from is not None:
            query = query.filter(Settlement.settlement_date >= date_from)
        if date_to is not None:
            query = query.filter(Settlement.settlement_date <= date_to)

        if page < 1:
            page = 1
        if page_size < 1 or page_size > 500:
            page_size = 50

        return (
            query.order_by(Settlement.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

    def get_settlement(self, settlement_id, store_id: int | None = None, user=None):
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view settlement for another store",
            )
            if user is not None
            else store_id
        )
        result = (
            self.db.query(Settlement)
            .filter(
                Settlement.id == settlement_id,
                Settlement.tenant_id == self.tenant_id,
            )
            .first()
        )

        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Settlement not found",
            )

        if effective_store_id is not None and result.store_id is not None and result.store_id != effective_store_id:
            if user is not None:
                enforce_single_store_access(
                    self.db,
                    user,
                    result.store_id,
                    active_store_id=store_id,
                    cross_store_msg="Access denied: settlement belongs to another store",
                    not_found_msg="Settlement not found",
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Settlement not found",
                )

        return result

    def create_webhook_log(
        self,
        data: PaymentWebhookLogCreate,
        user=None,
    ):
        payment = get_payment_by_transaction_id(
            self.db,
            self.tenant_id,
            data.transaction_id,
        )

        if payment is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment transaction not found",
            )
        self._enforce_payment_store(user, payment, not_found_msg="Payment transaction not found")

        existing = (
            self.db.query(PaymentWebhookLog)
            .filter(
                PaymentWebhookLog.tenant_id == self.tenant_id,
                PaymentWebhookLog.event_type == data.event_type,
                PaymentWebhookLog.transaction_id == data.transaction_id,
            )
            .first()
        )

        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook event already exists for this transaction",
            )

        try:
            payload = json.loads(data.payload)
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook payload must contain valid JSON",
            )

        if payload in ({}, [], "", None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook payload cannot be empty",
            )

        webhook = PaymentWebhookLog(
            tenant_id=self.tenant_id,
            event_type=data.event_type,
            transaction_id=data.transaction_id,
            payload=data.payload,
            status=data.status,
        )

        self.db.add(webhook)

        try:
            self.db.commit()
            self.db.refresh(webhook)
        except IntegrityError:
            self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook log could not be created",
            )

        return webhook

    def list_webhook_logs(
        self,
        store_id: int | None = None,
        status: str | None = None,
        event_type: str | None = None,
        transaction_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
        user=None,
    ):
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view webhooks of another store",
                not_found_msg="Store not found",
            )
            if user is not None
            else store_id
        )
        query = (
            self.db.query(PaymentWebhookLog)
            .filter(
                PaymentWebhookLog.tenant_id == self.tenant_id,
            )
        )
        if effective_store_id is not None:
            query = (
                query.join(
                    Payment,
                    (Payment.tenant_id == self.tenant_id)
                    & (Payment.transaction_id == PaymentWebhookLog.transaction_id),
                )
                .join(
                    Order,
                    (Order.id == Payment.order_id)
                    & (Order.tenant_id == self.tenant_id),
                )
                .filter(Order.store_id == effective_store_id)
            )
        if status is not None:
            query = query.filter(PaymentWebhookLog.status == status)
        if event_type is not None:
            query = query.filter(PaymentWebhookLog.event_type == event_type)
        if transaction_id is not None:
            query = query.filter(PaymentWebhookLog.transaction_id == transaction_id)

        if page < 1:
            page = 1
        if page_size < 1 or page_size > 500:
            page_size = 50

        return (
            query.order_by(PaymentWebhookLog.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

    def get_webhook_log(self, log_id, user=None):
        result = (
            self.db.query(PaymentWebhookLog)
            .filter(
                PaymentWebhookLog.id == log_id,
                PaymentWebhookLog.tenant_id == self.tenant_id,
            )
            .first()
        )

        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Webhook log not found",
            )
        if user is not None:
            payment = get_payment_by_transaction_id(
                self.db,
                self.tenant_id,
                result.transaction_id,
            )
            self._enforce_payment_store(user, payment, not_found_msg="Webhook log not found")

        return result

    def _verify_webhook_signature(
        self,
        payment: Payment,
        *,
        data: PaymentWebhookRequest,
        signature: str | None,
        raw_body: bytes | None,
        raise_on_failure: bool = True,
    ) -> bool:
        gateway = None
        if getattr(payment, "gateway_id", None) is not None:
            gateway = (
                self.db.query(PaymentGateway)
                .filter(
                    PaymentGateway.id == payment.gateway_id,
                    PaymentGateway.tenant_id == self.tenant_id,
                    PaymentGateway.is_active.is_(True),
                )
                .first()
            )
        else:
            active_with_secret = (
                self.db.query(PaymentGateway)
                .filter(
                    PaymentGateway.tenant_id == self.tenant_id,
                    PaymentGateway.is_active.is_(True),
                    PaymentGateway.webhook_secret.isnot(None),
                )
                .order_by(PaymentGateway.id.asc())
                .all()
            )
            non_empty = [g for g in active_with_secret if (resolve_gateway_credentials(g)["webhook_secret"] or "").strip()]
            if len(non_empty) == 1:
                gateway = non_empty[0]

        secret = resolve_gateway_credentials(gateway)["webhook_secret"] if gateway else ""
        if not secret and (gateway is None or (gateway.provider or "").lower() == "razorpay"):
            secret = (settings.RAZORPAY_WEBHOOK_SECRET or "").strip()
        if not secret:
            if not raise_on_failure:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Payment gateway webhook signing secret is not configured",
                )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Payment gateway webhook signing secret is not configured",
            )

        provided = (signature or "").strip()
        if provided.lower().startswith("sha256="):
            provided = provided[7:].strip()
        if not provided:
            if not raise_on_failure:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Missing webhook signature",
                )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing webhook signature",
            )

        body_bytes = (
            raw_body
            if raw_body is not None
            else json.dumps(data.model_dump(), separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        expected = hmac.new(
            secret.encode("utf-8"),
            body_bytes,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(expected.lower(), provided.lower()):
            if not raise_on_failure:
                return False
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature",
            )
        return True

    @staticmethod
    def resolve_payments_by_transaction_global(
        db: Session,
        transaction_ids: list[str],
    ) -> list[Payment]:
        cleaned = [str(tx).strip() for tx in transaction_ids if tx and str(tx).strip()]
        if not cleaned:
            return []
        return (
            db.query(Payment)
            .filter(
                or_(
                    Payment.transaction_id.in_(cleaned),
                    Payment.gateway_transaction_id.in_(cleaned),
                )
            )
            .order_by(Payment.id.desc())
            .all()
        )

    @staticmethod
    def resolve_payment_by_transaction_global(
        db: Session,
        transaction_ids: list[str],
    ) -> Payment | None:
        matches = PaymentService.resolve_payments_by_transaction_global(db, transaction_ids)
        return matches[0] if matches else None

    def _dispatch_payment_notifications(
        self,
        locked_payment: Payment,
        order: Order | None,
    ) -> None:
        notify_order = order or getattr(locked_payment, "order", None)
        try:
            from app.services.notification_events import emit_payment_event
            emit_payment_event(
                self.db,
                payment=locked_payment,
                tenant_id=self.tenant_id,
                order=notify_order,
            )
        except Exception:
            pass
        if (locked_payment.status or "").strip().lower() == "completed":
            try:
                customer = getattr(notify_order, "customer", None) if notify_order else None
                if customer and customer.phone and getattr(customer, "whatsapp_opt_in", True):
                    from app.tasks.whatsapp_tasks import send_whatsapp_message_task
                    send_whatsapp_message_task.delay(
                        phone=customer.phone,
                        message=(
                            f"Payment received for order #{notify_order.order_number}. "
                            f"Amount: Rs. {locked_payment.amount:,.2f}. Thank you."
                        ),
                        tenant_id=self.tenant_id,
                        store_id=notify_order.store_id,
                    )
                if customer and customer.phone:
                    from app.services.sms_service import SMSService

                    sms_service = SMSService(self.db)
                    if sms_service.is_automation_enabled(
                        self.tenant_id,
                        "auto_send_payment_confirm",
                        store_id=notify_order.store_id,
                    ):
                        sms_service.send_payment_confirmation_sms(
                            tenant_id=self.tenant_id,
                            store_id=notify_order.store_id,
                            customer_id=customer.id,
                            order_id=notify_order.id,
                            order_number=notify_order.order_number,
                            amount=locked_payment.amount,
                            phone=customer.phone,
                        )
            except Exception as exc:
                logger.warning(
                    "Could not queue payment confirmation for payment %s: %s",
                    locked_payment.id,
                    exc,
                )

        try:
            from app.api.v1.realtime.router import notify_payment_update
            notify_payment_update(
                self.db,
                self.tenant_id,
                locked_payment.transaction_id or locked_payment.gateway_transaction_id or "",
                locked_payment.status,
                {
                    "payment_id": locked_payment.id,
                    "order_id": locked_payment.order_id,
                    "amount": float(locked_payment.amount),
                    "gateway_transaction_id": locked_payment.gateway_transaction_id,
                },
            )
        except Exception as exc:
            logger.debug("Realtime payment notification skipped: %s", exc)

    def _apply_webhook_transition(
        self,
        *,
        payment_id: int,
        event_type: str,
        transaction_key: str,
        normalized_status: str,
        raw_status: str,
        payload_data,
        gateway_transaction_id: str | None = None,
        store_gateway_response: str | None = None,
        raw_transaction_id: str | None = None,
    ) -> dict:
        from app.services.inventory_service import InventoryService

        payload_dict = (
            payload_data
            if isinstance(payload_data, dict)
            else (
                json.loads(payload_data)
                if isinstance(payload_data, str) and payload_data.strip().startswith("{")
                else {}
            )
        )
        gw_ref_id = (
            payload_dict.get("gateway_refund_id")
            or payload_dict.get("refund_id")
            or payload_dict.get("id")
        )
        is_refund_event = event_type in ("refund.processed", "refund.failed", "payment.refunded")
        effective_tx_key = (
            f"{transaction_key}:{gw_ref_id}"[:100]
            if (is_refund_event and gw_ref_id and not str(transaction_key).endswith(f":{gw_ref_id}"))
            else transaction_key
        )

        try:
            payment_meta = (
                self.db.query(Payment)
                .filter(
                    Payment.id == payment_id,
                    Payment.tenant_id == self.tenant_id,
                )
                .first()
            )
            if payment_meta is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Payment transaction not found",
                )

            order_id = payment_meta.order_id

            # Strict global lock order: Order -> Invoice -> Payment -> PaymentWebhookLog -> Refund
            order = None
            if order_id is not None:
                order = (
                    self.db.query(Order)
                    .populate_existing()
                    .filter(
                        Order.id == order_id,
                        Order.tenant_id == self.tenant_id,
                    )
                    .with_for_update()
                    .first()
                )

            locked_inv = None
            if is_refund_event:
                from app.models.invoice import Invoice
                from app.models.refund import Refund

                pre_inv_id = payment_meta.invoice_id
                if pre_inv_id is None and gw_ref_id:
                    pre_inv_id = (
                        self.db.query(Refund.invoice_id)
                        .filter(
                            Refund.tenant_id == self.tenant_id,
                            Refund.gateway_refund_id == str(gw_ref_id),
                        )
                        .scalar()
                    )
                if pre_inv_id is None:
                    pre_inv_id = (
                        self.db.query(Refund.invoice_id)
                        .filter(
                            Refund.tenant_id == self.tenant_id,
                            Refund.transaction_id == payment_meta.id,
                            Refund.refund_method == "upi",
                            Refund.refund_status.in_(["awaiting_transfer", "initiated"]),
                        )
                        .order_by(Refund.id.asc())
                        .limit(1)
                        .scalar()
                    )
                if pre_inv_id is None and order_id is not None:
                    pre_inv_id = (
                        self.db.query(Invoice.id)
                        .filter(Invoice.order_id == order_id, Invoice.tenant_id == self.tenant_id)
                        .limit(1)
                        .scalar()
                    )
                if pre_inv_id is not None:
                    locked_inv = (
                        self.db.query(Invoice)
                        .populate_existing()
                        .filter(Invoice.id == pre_inv_id, Invoice.tenant_id == self.tenant_id)
                        .with_for_update()
                        .first()
                    )

            locked_payment = (
                self.db.query(Payment)
                .populate_existing()
                .filter(
                    Payment.id == payment_id,
                    Payment.tenant_id == self.tenant_id,
                )
                .with_for_update()
                .first()
            )
            if locked_payment is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Payment transaction not found",
                )

            existing_log = (
                self.db.query(PaymentWebhookLog)
                .filter(
                    PaymentWebhookLog.tenant_id == self.tenant_id,
                    PaymentWebhookLog.event_type == event_type,
                    PaymentWebhookLog.transaction_id == effective_tx_key,
                )
                .with_for_update()
                .first()
            )
            if existing_log is not None:
                return {
                    "message": "Webhook event already processed",
                    "webhook_id": existing_log.id,
                    "payment_id": locked_payment.id,
                    "transaction_id": locked_payment.transaction_id,
                    "status": locked_payment.status,
                    "idempotent": True,
                }

            if order is not None and (order.status or "").strip().lower() in ("cancelled", "canceled"):
                raise ConflictException(
                    f"Cannot process payment webhook for cancelled order #{order.order_number}"
                )

            cur_pay_status = (locked_payment.status or "pending").strip().lower()
            if cur_pay_status in ("cancelled", "canceled"):
                raise ConflictException("Cannot process webhook for cancelled payment")
            if cur_pay_status == "refunded" and normalized_status != "refunded" and event_type not in ("refund.processed", "refund.failed"):
                raise ConflictException("Cannot change status of refunded payment via webhook")
            if cur_pay_status == "completed" and normalized_status == "failed" and event_type != "refund.failed":
                raise ConflictException("Cannot mark completed payment as failed via webhook")

            matched_refund = None
            if is_refund_event:
                from app.models.invoice import Invoice
                from app.models.refund import Refund
                from app.services.billing_service import BillingService

                wh_currency = payload_dict.get("currency")
                if wh_currency is not None and str(wh_currency).strip().upper() != "INR":
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Unsupported refund webhook currency '{wh_currency}'; expected INR",
                    )

                utr_ref = payload_dict.get("refund_reference") or payload_dict.get("utr")
                if gw_ref_id:
                    matched_refund = (
                        self.db.query(Refund)
                        .filter(
                            Refund.tenant_id == self.tenant_id,
                            Refund.gateway_refund_id == str(gw_ref_id),
                        )
                        .with_for_update()
                        .first()
                    )
                if matched_refund is None:
                    unsettled_candidates = (
                        self.db.query(Refund)
                        .filter(
                            Refund.tenant_id == self.tenant_id,
                            Refund.transaction_id == locked_payment.id,
                            Refund.refund_method == "upi",
                            Refund.refund_status.in_(["awaiting_transfer", "initiated"]),
                        )
                        .order_by(Refund.id.asc())
                        .with_for_update()
                        .all()
                    )
                    if len(unsettled_candidates) > 1 and not gw_ref_id:
                        raise ConflictException(
                            "Ambiguous refund webhook: multiple unsettled UPI refunds exist for this payment without gateway_refund_id"
                        )
                    matched_refund = unsettled_candidates[0] if unsettled_candidates else None

                if matched_refund is not None:
                    wh_amt_raw = payload_dict.get("amount") if payload_dict.get("amount") is not None else payload_dict.get("refund_amount")
                    wh_paise_raw = payload_dict.get("amount_paise")
                    expected_amt = Decimal(str(matched_refund.refund_amount)).quantize(Decimal("0.01"))
                    if wh_paise_raw is not None:
                        wh_amt = (Decimal(str(wh_paise_raw)) / Decimal("100")).quantize(Decimal("0.01"))
                        if abs(wh_amt - expected_amt) > Decimal("0.01"):
                            raise HTTPException(
                                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail=f"Refund webhook amount ({wh_amt}) does not match expected refund ({expected_amt})",
                            )
                    elif wh_amt_raw is not None:
                        wh_amt = Decimal(str(wh_amt_raw)).quantize(Decimal("0.01"))
                        if abs(wh_amt - expected_amt) > Decimal("0.01"):
                            raise HTTPException(
                                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail=f"Refund webhook amount ({wh_amt}) does not match expected refund ({expected_amt})",
                            )

                    if event_type == "refund.failed" or normalized_status == "failed":
                        if matched_refund.refund_status != "completed":
                            matched_refund.refund_status = "failed"
                            matched_refund.failure_reason = str(
                                payload_dict.get("failure_reason")
                                or payload_dict.get("reason")
                                or "Gateway refund failed"
                            )
                    else:
                        if matched_refund.refund_status != "completed":
                            inv_obj = (
                                locked_inv
                                if (locked_inv is not None and locked_inv.id == matched_refund.invoice_id)
                                else (
                                    self.db.query(Invoice)
                                    .populate_existing()
                                    .filter(Invoice.id == matched_refund.invoice_id, Invoice.tenant_id == self.tenant_id)
                                    .with_for_update()
                                    .first()
                                    if locked_inv is None
                                    else None
                                )
                            )
                            if matched_refund.refund_status == "failed" and inv_obj is not None:
                                eligible = BillingService(self.db)._eligible_paid_amount(inv_obj)
                                other_active = Decimal(
                                    str(
                                        self.db.query(func.coalesce(func.sum(Refund.refund_amount), 0))
                                        .filter(
                                            Refund.invoice_id == inv_obj.id,
                                            Refund.tenant_id == self.tenant_id,
                                            Refund.id != matched_refund.id,
                                            or_(
                                                Refund.status == "pending",
                                                and_(
                                                    Refund.status == "approved",
                                                    func.coalesce(Refund.refund_status, "completed") != "failed",
                                                ),
                                            ),
                                        )
                                        .scalar()
                                        or 0
                                    )
                                )
                                if other_active + expected_amt > eligible:
                                    raise ConflictException(
                                        "Delayed refund.processed webhook exceeds remaining eligible paid invoice amount"
                                    )
                            matched_refund.refund_status = "completed"
                            matched_refund.settled_at = datetime.utcnow()
                            matched_refund.failure_reason = None
                            if utr_ref:
                                matched_refund.refund_reference = str(utr_ref).strip()
                            elif gw_ref_id and not matched_refund.refund_reference:
                                matched_refund.refund_reference = str(gw_ref_id).strip()
                            self.db.flush()
                            if inv_obj is not None:
                                BillingService(self.db)._sync_invoice_refunded_status(inv_obj, order)

            if not is_refund_event:
                locked_payment.status = normalized_status
            if gateway_transaction_id:
                locked_payment.gateway_transaction_id = gateway_transaction_id
            if store_gateway_response is not None:
                locked_payment.gateway_response = store_gateway_response

            if normalized_status == "completed":
                locked_payment.paid_at = locked_payment.paid_at or datetime.utcnow()
                if order is not None:
                    cur_order_status = (order.status or "").strip().lower()
                    if cur_order_status in ("pending", "pending_payment"):
                        claimed_order = (
                            self.db.query(Order)
                            .filter(
                                Order.id == order.id,
                                Order.tenant_id == self.tenant_id,
                                func.lower(func.coalesce(Order.status, "")).in_(
                                    ["pending", "pending_payment"]
                                ),
                            )
                            .update(
                                {
                                    Order.status: "confirmed",
                                    Order.payment_status: "paid",
                                },
                                synchronize_session=False,
                            )
                        )
                        if claimed_order == 0:
                            raise ConflictException(
                                f"Order #{order.order_number} status changed concurrently during webhook"
                            )
                        order.status = "confirmed"
                        order.payment_status = "paid"
                    else:
                        order.payment_status = "paid"
            elif normalized_status == "failed" and order is not None and not is_refund_event:
                if (order.payment_status or "").strip().lower() != "paid":
                    order.payment_status = "failed"
            elif normalized_status == "refunded" and order is not None and matched_refund is None:
                order.payment_status = "refunded"

            payload_str = (
                payload_data
                if isinstance(payload_data, str)
                else json.dumps(payload_data)
            )
            webhook = PaymentWebhookLog(
                tenant_id=self.tenant_id,
                event_type=event_type,
                transaction_id=effective_tx_key,
                payload=payload_str,
                status=raw_status,
            )
            self.db.add(webhook)
            self.db.flush()

            self.db.commit()
            self.db.refresh(webhook)
            self.db.refresh(locked_payment)

            self._dispatch_payment_notifications(locked_payment, order)

            return {
                "message": "Webhook processed successfully",
                "webhook_id": webhook.id,
                "payment_id": locked_payment.id,
                "transaction_id": locked_payment.transaction_id,
                "status": locked_payment.status,
            }
        except IntegrityError:
            self.db.rollback()
            existing_after = (
                self.db.query(PaymentWebhookLog)
                .filter(
                    PaymentWebhookLog.tenant_id == self.tenant_id,
                    PaymentWebhookLog.event_type == event_type,
                    PaymentWebhookLog.transaction_id == effective_tx_key,
                )
                .first()
            )
            if existing_after is not None:
                lookup_tx = raw_transaction_id or transaction_key
                p_after = get_payment_by_transaction_id(self.db, self.tenant_id, lookup_tx)
                return {
                    "message": "Webhook event already processed",
                    "webhook_id": existing_after.id,
                    "payment_id": p_after.id if p_after else payment_id,
                    "transaction_id": p_after.transaction_id if p_after else lookup_tx,
                    "status": p_after.status if p_after else normalized_status,
                    "idempotent": True,
                }
            raise ConflictException("Webhook conflict while processing payment event")
        except OperationalError as exc:
            self.db.rollback()
            InventoryService._raise_if_mysql_lock_conflict(exc)
            raise
        except Exception:
            self.db.rollback()
            raise

    def finalize_gateway_webhook(
        self,
        *,
        payment_id: int,
        event_type: str,
        transaction_key: str,
        normalized_status: str,
        raw_status: str,
        payload: dict,
        gateway_transaction_id: str | None = None,
    ) -> dict:
        if normalized_status == "pending":
            return {
                "success": True,
                "message": "Webhook received with pending status",
                "payment_id": payment_id,
                "status": "pending",
            }
        result = self._apply_webhook_transition(
            payment_id=payment_id,
            event_type=event_type,
            transaction_key=transaction_key,
            normalized_status=normalized_status,
            raw_status=raw_status,
            payload_data=payload,
            gateway_transaction_id=gateway_transaction_id,
            store_gateway_response=json.dumps(payload),
        )
        result["success"] = True
        return result

    def webhook_handler(
        self,
        data: PaymentWebhookRequest,
        *,
        raw_body: bytes | None = None,
        signature: str | None = None,
        user=None,
    ):
        transaction_id = self._normalize_optional_tx_id(data.transaction_id)
        if not transaction_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Transaction ID is required",
            )

        payment_read = get_payment_by_transaction_id(
            self.db,
            self.tenant_id,
            transaction_id,
        )

        if payment_read is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment transaction not found",
            )

        self._enforce_payment_store(
            user,
            payment_read,
            not_found_msg="Payment transaction not found",
        )
        self._verify_webhook_signature(
            payment_read,
            data=data,
            signature=signature,
            raw_body=raw_body,
        )

        if data.status == "failed" or data.event_type in ("payment.failed", "refund.failed"):
            normalized_status = "failed"
        elif data.event_type in ("payment.refunded", "refund.processed"):
            normalized_status = "refunded"
        elif data.event_type == "payment.completed":
            normalized_status = "completed"
        else:
            normalized_status = "completed" if data.status in ("processed", "success") else data.status

        return self._apply_webhook_transition(
            payment_id=payment_read.id,
            event_type=data.event_type,
            transaction_key=transaction_id,
            normalized_status=normalized_status,
            raw_status=data.status,
            payload_data=data.payload,
            raw_transaction_id=transaction_id,
        )

    def create_gateway(
        self,
        data: PaymentGatewayCreate,
        user=None,
        store_id: int | None = None,
    ):
        requested_store_id = store_id if store_id is not None else getattr(data, "store_id", None)
        effective_store_id = (
            resolve_authorized_store_id(
                self.db,
                user,
                requested_store_id,
                allow_tenant_default=False,
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create payment gateway for another store",
            )
            if user is not None
            else requested_store_id
        )

        existing_name = (
            self.db.query(PaymentGateway)
            .filter(
                PaymentGateway.tenant_id == self.tenant_id,
                PaymentGateway.gateway_name == data.gateway_name,
            )
            .first()
        )

        if existing_name is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Gateway name already exists",
            )

        existing_merchant = (
            self.db.query(PaymentGateway)
            .filter(
                PaymentGateway.tenant_id == self.tenant_id,
                PaymentGateway.merchant_id == data.merchant_id,
            )
            .first()
        )

        if existing_merchant is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Merchant ID already exists",
            )

        try:
            return create_gateway(
                self.db,
                self.tenant_id,
                data,
                store_id=effective_store_id,
            )
        except IntegrityError:
            self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment gateway could not be created",
            )

    def list_gateways(self, store_id: int | None = None, user=None):
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view payment gateways for another store",
            )
            if user is not None
            else store_id
        )
        return list_gateways(
            self.db,
            self.tenant_id,
            store_id=effective_store_id,
        )

    def get_gateway(self, gateway_id, store_id: int | None = None, user=None):
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view payment gateway for another store",
            )
            if user is not None
            else store_id
        )
        result = get_gateway(
            self.db,
            self.tenant_id,
            gateway_id,
        )

        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment gateway not found",
            )

        if effective_store_id is not None and result.store_id is not None and result.store_id != effective_store_id:
            if user is not None:
                enforce_single_store_access(
                    self.db,
                    user,
                    result.store_id,
                    active_store_id=store_id,
                    cross_store_msg="Access denied: payment gateway belongs to another store",
                    not_found_msg="Payment gateway not found",
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Payment gateway not found",
                )

        return result

    def update_gateway(
        self,
        gateway_id,
        data: PaymentGatewayUpdate,
        user=None,
        store_id: int | None = None,
    ):
        gateway = self.get_gateway(gateway_id, store_id=store_id, user=user)

        if getattr(data, "store_id", None) is not None and user is not None:
            data.store_id = resolve_authorized_store_id(
                self.db,
                user,
                data.store_id,
                allow_tenant_default=False,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot move payment gateway to another store",
            )

        if data.gateway_name is not None:
            duplicate_name = (
                self.db.query(PaymentGateway)
                .filter(
                    PaymentGateway.tenant_id == self.tenant_id,
                    PaymentGateway.gateway_name == data.gateway_name,
                    PaymentGateway.id != gateway_id,
                )
                .first()
            )

            if duplicate_name is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Gateway name already exists",
                )

        if data.merchant_id is not None:
            duplicate_merchant = (
                self.db.query(PaymentGateway)
                .filter(
                    PaymentGateway.tenant_id == self.tenant_id,
                    PaymentGateway.merchant_id == data.merchant_id,
                    PaymentGateway.id != gateway_id,
                )
                .first()
            )

            if duplicate_merchant is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Merchant ID already exists",
                )

        try:
            result = update_gateway(
                self.db,
                self.tenant_id,
                gateway_id,
                data,
            )
        except IntegrityError:
            self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment gateway could not be updated",
            )

        if result is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment gateway not found",
            )

        return result

    def delete_gateway(self, gateway_id, user=None, store_id: int | None = None):
        gateway = self.get_gateway(gateway_id, store_id=store_id, user=user)
        if gateway is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Payment gateway not found",
            )

        return delete_gateway(
            self.db,
            self.tenant_id,
            gateway_id,
        )
