from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from importlib import import_module
from typing import Any, Optional, Union
import uuid

from sqlalchemy import case, extract, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.core.exceptions import (
    AppException,
    ConflictException,
    NotFoundException,
)
from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.core.config import get_settings
from app.models.customer import (
    Customer,
    CustomerFeedback,
    CustomerWallet,
    WalletTransaction,
    LoyaltyPoint,
    CustomerCommunication,
    CustomerReferral,
    CustomerNote,
    CustomerLedgerEntry,
)
from app.models.invoice import Invoice
from app.models.order import Order
from app.repositories.customer_repo import (
    get_filtered_customers,
    get_filtered_customers_with_counts,
    get_customer_stats,
    get_customers_for_export,
    delete_customer as repo_delete_customer,
)
from app.schemas.customer import (
    CustomerLedgerStatementResponse,
)
from app.services.document_renderer_service import DocumentRenderer
from app.services.document_settings_service import DocumentSettingsService
from app.services.excel_export_service import ExcelExportService
from app.utils.constants import OrderStatus
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
from app.utils.public_links import create_public_document_token


settings = get_settings()


def fetch_customers(
    db: Session,
    tenant_id: int,
    name: Optional[str] = None,
    mobile: Optional[str] = None,
    segment: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    store_id: Optional[int] = None,
):
    return get_filtered_customers(
        db=db,
        tenant_id=tenant_id,
        name=name,
        mobile=mobile,
        segment=segment,
        status=status,
        search=search,
        page=page,
        page_size=page_size,
        store_id=store_id,
    )


def fetch_customers_with_counts(
    db: Session,
    tenant_id: int,
    name: Optional[str] = None,
    mobile: Optional[str] = None,
    segment: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    store_id: Optional[int] = None,
):
    items, total, eff_page, eff_size, total_pages, counts = get_filtered_customers_with_counts(
        db=db,
        tenant_id=tenant_id,
        name=name,
        mobile=mobile,
        segment=segment,
        status=status,
        search=search,
        page=page,
        page_size=page_size,
        store_id=store_id,
    )
    return {
        "success": True,
        "message": "Customers retrieved successfully" if items else "No customers found",
        "items": items,
        "total": total,
        "page": eff_page,
        "page_size": eff_size,
        "total_pages": total_pages,
        "counts": counts,
    }


def fetch_customer_stats(
    db: Session,
    tenant_id: int,
    store_id: Optional[int] = None,
):
    return get_customer_stats(
        db=db,
        tenant_id=tenant_id,
        store_id=store_id,
    )


class CustomerService:

    def __init__(self, db: Session):
        self.db = db

    def create_customer(
        self,
        tenant_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Customer:

        requested_store_id = store_id if store_id is not None else getattr(data, "store_id", None)
        if user is not None:
            effective_store_id = resolve_authorized_store_id(
                self.db,
                user,
                requested_store_id,
                allow_tenant_default=False,
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create customer for another store",
            )
        else:
            effective_store_id = requested_store_id

        if data.email:
            email_val = str(data.email).strip().lower()
            existing_email = (
                self.db.query(Customer)
                .filter(
                    Customer.email == email_val,
                    Customer.tenant_id == tenant_id,
                )
                .first()
            )
            if existing_email:
                raise ConflictException("Customer with this email already exists")

        existing_phone = (
            self.db.query(Customer)
            .filter(
                Customer.phone == data.phone,
                Customer.tenant_id == tenant_id,
            )
            .first()
        )
        if existing_phone:
            raise ConflictException("Customer with this phone number already exists")

        if data.gstin:
            existing_gstin = (
                self.db.query(Customer)
                .filter(
                    Customer.gstin == data.gstin,
                    Customer.tenant_id == tenant_id,
                )
                .first()
            )
            if existing_gstin:
                raise ConflictException("GSTIN already exists")

        customer_data = data.model_dump()
        customer_data.pop("outstanding_balance", None)
        customer_data["store_id"] = effective_store_id
        if customer_data.get("email"):
            customer_data["email"] = str(customer_data["email"]).strip().lower()

        customer = Customer(
            tenant_id=tenant_id,
            total_spend=0,
            loyalty_points=0,
            outstanding_balance=Decimal("0.00"),
            **customer_data,
        )

        try:
            self.db.add(customer)
            self.db.commit()
            self.db.refresh(customer)

            # Auditable opening balance ledger entry if initial dues exist
            opening_balance = Decimal(str(customer.outstanding_balance or Decimal("0.00")))
            if opening_balance != Decimal("0.00"):
                entry_type = "DEBIT" if opening_balance > Decimal("0.00") else "CREDIT"
                notes = (
                    "Opening balance recorded during customer creation"
                    if opening_balance > Decimal("0.00")
                    else "Opening advance credit recorded during customer creation"
                )
                ledger_entry = CustomerLedgerEntry(
                    tenant_id=tenant_id,
                    customer_id=customer.id,
                    entry_type=entry_type,
                    amount=abs(opening_balance),
                    balance_after=opening_balance,
                    reference_no="OPENING-BALANCE",
                    notes=notes,
                )
                self.db.add(ledger_entry)
                self.db.commit()
                self.db.refresh(customer)
        except IntegrityError as exc:
            self.db.rollback()
            err_msg = str(exc).lower()
            if "ix_customers_phone" in err_msg or "customers.phone" in err_msg or "uq_customer_tenant_phone" in err_msg or "phone" in err_msg:
                raise ConflictException("Customer with this phone number already exists")
            if "ix_customers_email" in err_msg or "customers.email" in err_msg or "uq_customer_tenant_email" in err_msg or "email" in err_msg:
                raise ConflictException("Customer with this email already exists")
            if "gstin" in err_msg:
                raise ConflictException("GSTIN already exists")
            raise

        # Automatic customer role and user assignment
        try:
            from app.models.role import Role
            from app.models.user import User
            from app.core.security import get_password_hash
            import secrets

            customer_role = (
                self.db.query(Role)
                .filter(
                    Role.tenant_id == tenant_id,
                    func.lower(Role.name) == "customer",
                )
                .first()
            )
            if not customer_role:
                customer_role = Role(
                    tenant_id=tenant_id,
                    name="customer",
                    description="Retail store customer account with access to personal orders, loyalty, and profile.",
                    permissions=[],
                    is_system=True,
                )
                self.db.add(customer_role)
                self.db.flush()

            user_phone = getattr(customer, "phone", None)
            user_email = (getattr(customer, "email", None) or "").strip().lower()
            if not user_email and user_phone:
                user_email = f"{user_phone}@customer.retailos.local"

            existing_user = None
            if user_phone or user_email:
                q = self.db.query(User).filter(
                    User.tenant_id == tenant_id,
                    User.is_deleted.is_(False),
                )
                if user_phone and user_email:
                    existing_user = q.filter((User.phone == user_phone) | (User.email == user_email)).first()
                elif user_phone:
                    existing_user = q.filter(User.phone == user_phone).first()
                else:
                    existing_user = q.filter(User.email == user_email).first()

            if not existing_user:
                customer_user = User(
                    tenant_id=tenant_id,
                    store_id=customer.store_id,
                    role_id=customer_role.id,
                    email=user_email,
                    phone=user_phone,
                    full_name=customer.name,
                    password_hash=get_password_hash(secrets.token_urlsafe(16)),
                    is_active=True,
                    is_deleted=False,
                )
                self.db.add(customer_user)
                self.db.commit()
            elif existing_user.role_id != customer_role.id:
                if existing_user.role and existing_user.role.name not in ("admin", "owner", "superadmin"):
                    existing_user.role_id = customer_role.id
                    self.db.commit()
        except Exception:
            # Non-blocking: ensure customer creation succeeds even if user linking encounters soft warning
            try:
                self.db.rollback()
            except Exception:
                pass

        return customer

    def _store_customer_subquery(self, tenant_id: int, store_id: int):
        order_subq = (
            self.db.query(Order.customer_id)
            .filter(
                Order.tenant_id == tenant_id,
                Order.store_id == store_id,
                Order.customer_id.isnot(None),
            )
        )
        return (
            self.db.query(Customer.id)
            .filter(
                Customer.tenant_id == tenant_id,
                or_(
                    Customer.store_id == store_id,
                    Customer.id.in_(order_subq),
                ),
            )
        )

    def _resolve_store_scope(
        self,
        user=None,
        store_id: Optional[int] = None,
    ) -> Optional[int]:
        if user is not None:
            return resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view customer data for another store",
            )
        return store_id

    def get_customer(
        self,
        tenant_id: int,
        customer_id: int,
        user=None,
        store_id: Optional[int] = None,
    ) -> Customer:

        effective_store_id = self._resolve_store_scope(user=user, store_id=store_id)
        customer = (
            self.db.query(Customer)
            .filter(
                Customer.id == customer_id,
                Customer.tenant_id == tenant_id,
            )
            .first()
        )
        if not customer:
            raise NotFoundException("Customer not found")

        if effective_store_id is not None:
            if customer.store_id == effective_store_id:
                return customer
            has_store_orders = (
                self.db.query(Order.id)
                .filter(
                    Order.tenant_id == tenant_id,
                    Order.customer_id == customer_id,
                    Order.store_id == effective_store_id,
                )
                .first()
                is not None
            )
            if not has_store_orders:
                if customer.store_id is not None:
                    enforce_single_store_access(
                        self.db,
                        user,
                        customer.store_id,
                        active_store_id=store_id,
                        cross_store_msg="Access denied: customer belongs to another store",
                        not_found_msg="Customer not found",
                    )
                other_order = (
                    self.db.query(Order.store_id)
                    .filter(
                        Order.tenant_id == tenant_id,
                        Order.customer_id == customer_id,
                        Order.store_id.isnot(None),
                    )
                    .first()
                )
                if other_order is not None:
                    enforce_single_store_access(
                        self.db,
                        user,
                        other_order[0],
                        active_store_id=store_id,
                        cross_store_msg="Access denied: customer belongs to another store",
                        not_found_msg="Customer not found",
                    )

        return customer

    def list_customers(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ) -> list[Customer]:
        effective_store_id = self._resolve_store_scope(user=user, store_id=store_id)
        query = self.db.query(Customer).filter(Customer.tenant_id == tenant_id)
        if effective_store_id is not None:
            query = query.filter(Customer.id.in_(self._store_customer_subquery(tenant_id, effective_store_id)))
        return query.all()

    def update_customer(
        self,
        tenant_id: int,
        customer_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Customer:

        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        dump_data = data.model_dump(exclude_unset=True)

        if "store_id" in dump_data:
            new_store_id = dump_data["store_id"]
            if user is not None:
                if new_store_id is not None:
                    dump_data["store_id"] = resolve_authorized_store_id(
                        self.db,
                        user,
                        new_store_id,
                        allow_tenant_default=False,
                        missing_store_msg="Access denied: user has no assigned store",
                        cross_store_msg="Access denied: cannot move customer to another store",
                    )
                elif not is_tenant_wide_authorized(user, self.db):
                    raise AppException("Access denied: cannot unassign store from customer", status_code=403)

        if "email" in dump_data and dump_data["email"]:
            email_val = str(dump_data["email"]).strip().lower()
            existing_email = (
                self.db.query(Customer)
                .filter(
                    Customer.email == email_val,
                    Customer.tenant_id == tenant_id,
                    Customer.id != customer_id,
                )
                .first()
            )
            if existing_email:
                raise ConflictException("Customer with this email already exists")
            dump_data["email"] = email_val

        if "phone" in dump_data and dump_data["phone"]:
            existing_phone = (
                self.db.query(Customer)
                .filter(
                    Customer.phone == dump_data["phone"],
                    Customer.tenant_id == tenant_id,
                    Customer.id != customer_id,
                )
                .first()
            )
            if existing_phone:
                raise ConflictException("Customer with this phone number already exists")

        if "gstin" in dump_data and dump_data["gstin"]:
            existing_gstin = (
                self.db.query(Customer)
                .filter(
                    Customer.gstin == dump_data["gstin"],
                    Customer.tenant_id == tenant_id,
                    Customer.id != customer_id,
                )
                .first()
            )
            if existing_gstin:
                raise ConflictException("GSTIN already exists")

        # Validate geo-consistency between updated/existing address and GSTIN
        effective_address = dump_data.get("address", customer.address)
        effective_gstin = dump_data.get("gstin", customer.gstin)
        if effective_address and effective_gstin:
            from app.schemas.customer import validate_address_geo_consistency
            try:
                validate_address_geo_consistency(effective_address, effective_gstin)
            except ValueError as ve:
                raise AppException(str(ve), status_code=422)

        for key, value in dump_data.items():
            setattr(customer, key, value)

        try:
            self.db.commit()
            self.db.refresh(customer)
        except IntegrityError as exc:
            self.db.rollback()
            err_msg = str(exc).lower()
            if "ix_customers_phone" in err_msg or "customers.phone" in err_msg or "uq_customer_tenant_phone" in err_msg or "phone" in err_msg:
                raise ConflictException("Customer with this phone number already exists")
            if "ix_customers_email" in err_msg or "customers.email" in err_msg or "uq_customer_tenant_email" in err_msg or "email" in err_msg:
                raise ConflictException("Customer with this email already exists")
            if "gstin" in err_msg:
                raise ConflictException("GSTIN already exists")
            raise

        return customer

    def update_customer_status(
        self,
        tenant_id: int,
        customer_id: int,
        status: str,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        if status.lower() == "inactive" and customer.outstanding_balance and customer.outstanding_balance > Decimal("0.00"):
            raise AppException("Cannot deactivate customer with outstanding dues")
        customer.status = status
        self.db.commit()
        self.db.refresh(customer)
        return customer

    def add_loyalty_points(
        self,
        tenant_id: int,
        customer_id: int,
        points: int,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        current_points = customer.loyalty_points or 0
        new_balance = current_points + points
        customer.loyalty_points = new_balance

        loyalty = LoyaltyPoint(
            customer_id=customer_id,
            points_earned=points,
            points_redeemed=0,
            balance_points=new_balance,
            reason="Admin adjustment",
        )

        self.db.add(loyalty)
        self.db.commit()
        self.db.refresh(loyalty)
        return loyalty

    _MONTH_MAX_DAYS: dict[int, int] = {
        1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30,
        7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31,
    }

    def get_birthday_customers(
        self,
        tenant_id: int,
        month: Optional[int] = None,
        day: Optional[int] = None,
        customer_id: Optional[int] = None,
        store_id: Optional[int] = None,
        user=None,
    ):
        """Return birthday customers filtered by optional customer_id, month, day, and store."""
        store_id = self._resolve_store_scope(user=user, store_id=store_id)
        if day is not None and month is None:
            raise AppException("Month is required when day is provided", status_code=422)

        if month is not None:
            if not isinstance(month, int) or isinstance(month, bool) or not (1 <= month <= 12):
                raise AppException("Month must be an integer between 1 and 12", status_code=422)

        if day is not None:
            if not isinstance(day, int) or isinstance(day, bool) or not (1 <= day <= 31):
                raise AppException("Day must be an integer between 1 and 31", status_code=422)
            max_days = self._MONTH_MAX_DAYS[month]
            if day > max_days:
                raise AppException(
                    f"Invalid calendar date: month {month} does not have {day} days",
                    status_code=422,
                )

        if customer_id is not None:
            customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
            if customer.birthday is None:
                return {
                    "success": True,
                    "message": f"Customer #{customer_id} has no birthday recorded",
                    "data": [],
                }
            if month is not None and customer.birthday.month != month:
                return {
                    "success": True,
                    "message": f"Customer #{customer_id} does not have a birthday in month {month:02d}",
                    "data": [],
                }
            if day is not None and customer.birthday.day != day:
                return {
                    "success": True,
                    "message": f"Customer #{customer_id} does not have a birthday on {day:02d}/{month:02d}",
                    "data": [],
                }
            return [customer]

        query = (
            self.db.query(Customer)
            .filter(
                Customer.tenant_id == tenant_id,
                Customer.birthday.isnot(None),
            )
        )
        if store_id is not None:
            query = query.filter(Customer.id.in_(self._store_customer_subquery(tenant_id, store_id)))
        if month is not None:
            query = query.filter(func.extract("month", Customer.birthday) == month)
        if day is not None:
            query = query.filter(func.extract("day", Customer.birthday) == day)

        customers = query.order_by(
            func.extract("month", Customer.birthday).asc(),
            func.extract("day", Customer.birthday).asc(),
            Customer.id.desc(),
        ).all()
        if not customers:
            if month is not None and day is not None:
                empty_msg = f"No customers with birthdays found for {day:02d}/{month:02d}"
            elif month is not None:
                empty_msg = f"No customers with birthdays found for month {month:02d}"
            else:
                empty_msg = "No customers with birthdays found"
            return {
                "success": True,
                "message": empty_msg,
                "data": [],
            }
        return customers

    def create_feedback(
        self,
        tenant_id: int,
        data,
    ):
        if (
            data.customer_id is None
            or not isinstance(data.customer_id, int)
            or isinstance(data.customer_id, bool)
            or data.customer_id <= 0
        ):
            raise AppException("Customer ID must be a positive integer", status_code=422)

        self.get_customer(tenant_id, data.customer_id)

        if data.invoice_id is not None:
            if (
                not isinstance(data.invoice_id, int)
                or isinstance(data.invoice_id, bool)
                or data.invoice_id <= 0
            ):
                raise AppException("Invoice ID must be a positive integer", status_code=422)

            invoice = (
                self.db.query(Invoice)
                .filter(
                    Invoice.id == data.invoice_id,
                    Invoice.tenant_id == tenant_id,
                )
                .first()
            )
            if not invoice:
                raise NotFoundException("Invoice not found")

            order = (
                self.db.query(Order)
                .filter(
                    Order.id == invoice.order_id,
                    Order.tenant_id == tenant_id,
                )
                .first()
            )
            if not order or order.customer_id is None or order.customer_id != data.customer_id:
                raise AppException("Invoice does not belong to this customer")

            existing_fb = (
                self.db.query(CustomerFeedback.id)
                .filter(
                    CustomerFeedback.customer_id == data.customer_id,
                    CustomerFeedback.invoice_id == data.invoice_id,
                )
                .first()
            )
            if existing_fb:
                raise ConflictException("Feedback has already been submitted for this invoice")

        feedback = CustomerFeedback(
            customer_id=data.customer_id,
            invoice_id=data.invoice_id,
            rating=data.rating,
            comments=data.comments,
            suggestions=data.suggestions,
            feedback=data.feedback,
        )

        try:
            self.db.add(feedback)
            self.db.commit()
            self.db.refresh(feedback)
        except IntegrityError:
            self.db.rollback()
            raise

        return feedback

    def get_wallet(
        self,
        tenant_id: int,
        customer_id: int,
        for_update: bool = False,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)

        query = (
            self.db.query(CustomerWallet)
            .filter(CustomerWallet.customer_id == customer.id)
        )
        if for_update:
            try:
                query = query.with_for_update()
            except Exception:
                pass

        wallet = query.first()

        if not wallet:
            wallet = CustomerWallet(
                tenant_id=tenant_id,
                customer_id=customer.id,
                current_balance=Decimal("0.00"),
            )
            try:
                self.db.add(wallet)
                self.db.commit()
                self.db.refresh(wallet)
            except IntegrityError:
                self.db.rollback()
                wallet = (
                    self.db.query(CustomerWallet)
                    .filter(CustomerWallet.customer_id == customer.id)
                    .first()
                )
        elif wallet.tenant_id is None:
            wallet.tenant_id = tenant_id
            self.db.flush()

        avail, exp = self.compute_wallet_expiry_balances(wallet)
        wallet.available_balance = avail
        wallet.expired_balance = exp
        return wallet

    def compute_wallet_expiry_balances(
        self,
        wallet: CustomerWallet,
        *,
        now_ts: Optional[datetime] = None,
        lock_transactions: bool = False,
    ) -> tuple[Decimal, Decimal]:
        """Compute FIFO expiry-aware spendable balance vs expired unspent credit balance."""
        now_ref = now_ts or datetime.utcnow()
        raw_current = Decimal(str(wallet.current_balance or 0)).quantize(Decimal("0.01"))
        tx_q = (
            self.db.query(WalletTransaction)
            .filter(WalletTransaction.wallet_id == wallet.id)
            .order_by(WalletTransaction.created_at.asc(), WalletTransaction.id.asc())
        )
        if lock_transactions:
            tx_q = tx_q.with_for_update()
        txs = tx_q.all()
        if not txs:
            return max(Decimal("0.00"), raw_current), Decimal("0.00")

        net_tx = Decimal("0.00")
        for tx in txs:
            amt = Decimal(str(tx.amount or 0)).quantize(Decimal("0.01"))
            if str(tx.transaction_type or "").upper() == "CREDIT":
                net_tx += amt
            else:
                net_tx -= amt

        # Preserve pre-existing legacy/direct wallet balances seeded without CREDIT tx rows as non-expiring base lots.
        lots: list[dict[str, Any]] = []
        untracked_base = (raw_current - net_tx).quantize(Decimal("0.01"))
        if untracked_base > Decimal("0.00"):
            lots.append({"remaining": untracked_base, "expires_at": None, "seq": -1})

        for idx, tx in enumerate(txs):
            amt = Decimal(str(tx.amount or 0)).quantize(Decimal("0.01"))
            if amt <= Decimal("0.00"):
                continue
            tx_type = str(tx.transaction_type or "").upper()
            if tx_type == "CREDIT":
                lots.append(
                    {
                        "remaining": amt,
                        "expires_at": getattr(tx, "expires_at", None),
                        "seq": idx,
                    }
                )
            elif tx_type == "DEBIT":
                debit_ts = getattr(tx, "created_at", None) or now_ref
                rem_to_consume = amt
                # Allocate debits chronologically against active (unexpired at debit time) credits, earliest-expiring first.
                active_lots = [
                    lot
                    for lot in lots
                    if lot["remaining"] > Decimal("0.00")
                    and (lot["expires_at"] is None or lot["expires_at"] >= debit_ts)
                ]
                active_lots.sort(
                    key=lambda lot: (
                        lot["expires_at"] is None,
                        lot["expires_at"] or datetime.max,
                        lot["seq"],
                    )
                )
                for lot in active_lots:
                    if rem_to_consume <= Decimal("0.00"):
                        break
                    take = min(lot["remaining"], rem_to_consume)
                    lot["remaining"] = (lot["remaining"] - take).quantize(Decimal("0.01"))
                    rem_to_consume = (rem_to_consume - take).quantize(Decimal("0.01"))

                # Legacy debits created prior to expiry enforcement fall back cleanly so historical totals reconcile.
                if rem_to_consume > Decimal("0.00"):
                    for lot in lots:
                        if lot["remaining"] <= Decimal("0.00"):
                            continue
                        take = min(lot["remaining"], rem_to_consume)
                        lot["remaining"] = (lot["remaining"] - take).quantize(Decimal("0.01"))
                        rem_to_consume = (rem_to_consume - take).quantize(Decimal("0.01"))
                        if rem_to_consume <= Decimal("0.00"):
                            break

        available = sum(
            (
                lot["remaining"]
                for lot in lots
                if lot["remaining"] > Decimal("0.00")
                and (lot["expires_at"] is None or lot["expires_at"] >= now_ref)
            ),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))
        available = min(max(Decimal("0.00"), raw_current), available)
        expired = sum(
            (
                lot["remaining"]
                for lot in lots
                if lot["remaining"] > Decimal("0.00")
                and lot["expires_at"] is not None
                and lot["expires_at"] < now_ref
            ),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))
        return available, expired

    def apply_wallet_credit(
        self,
        tenant_id: int,
        customer_id: int,
        amount: Decimal,
        *,
        reference_no: str,
        remarks: Optional[str] = None,
        refund_id: Optional[int] = None,
        invoice_id: Optional[int] = None,
        order_id: Optional[int] = None,
        expires_at: Optional[datetime] = None,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
        commit: bool = False,
    ) -> tuple[CustomerWallet, WalletTransaction]:
        amt_dec = Decimal(str(amount)).quantize(Decimal("0.01"))
        if amt_dec <= Decimal("0.00"):
            raise AppException("Wallet credit amount must be greater than zero", status_code=422)

        ref_clean = (reference_no or "").strip()
        if not ref_clean:
            raise AppException("Wallet transaction reference_no is required", status_code=422)

        customer = (
            self.db.query(Customer)
            .filter(Customer.id == customer_id, Customer.tenant_id == tenant_id)
            .first()
        )
        if not customer:
            raise NotFoundException("Customer not found")

        if user is not None:
            self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)

        wallet = (
            self.db.query(CustomerWallet)
            .populate_existing()
            .filter(CustomerWallet.customer_id == customer.id)
            .with_for_update()
            .first()
        )
        if not wallet:
            wallet = CustomerWallet(
                tenant_id=tenant_id,
                customer_id=customer.id,
                current_balance=Decimal("0.00"),
            )
            try:
                with self.db.begin_nested():
                    self.db.add(wallet)
                    self.db.flush()
            except IntegrityError:
                wallet = (
                    self.db.query(CustomerWallet)
                    .populate_existing()
                    .filter(CustomerWallet.customer_id == customer.id)
                    .with_for_update()
                    .first()
                )
        elif wallet.tenant_id is None:
            wallet.tenant_id = tenant_id

        if refund_id is not None:
            dup_refund_tx = (
                self.db.query(WalletTransaction)
                .filter(
                    WalletTransaction.tenant_id == tenant_id,
                    WalletTransaction.refund_id == refund_id,
                )
                .with_for_update()
                .first()
            )
            if dup_refund_tx:
                raise ConflictException("Store credit has already been issued to customer wallet for this refund")

        dup_ref = (
            self.db.query(WalletTransaction)
            .join(CustomerWallet, CustomerWallet.id == WalletTransaction.wallet_id)
            .join(Customer, Customer.id == CustomerWallet.customer_id)
            .filter(
                Customer.tenant_id == tenant_id,
                WalletTransaction.transaction_type == "CREDIT",
                WalletTransaction.reference_no == ref_clean,
            )
            .with_for_update()
            .first()
        )
        if dup_ref:
            raise ConflictException("Reference number already exists")

        wallet.current_balance = Decimal(str(wallet.current_balance or 0)).quantize(Decimal("0.01")) + amt_dec
        tx = WalletTransaction(
            tenant_id=tenant_id,
            wallet_id=wallet.id,
            refund_id=refund_id,
            invoice_id=invoice_id,
            order_id=order_id,
            transaction_type="CREDIT",
            amount=amt_dec,
            reference_no=ref_clean[:100],
            remarks=(remarks or "Wallet credit")[:255],
            expires_at=expires_at,
        )
        try:
            if commit:
                self.db.add(tx)
                self.db.commit()
                self.db.refresh(wallet)
                self.db.refresh(tx)
            else:
                with self.db.begin_nested():
                    self.db.add(tx)
                    self.db.flush()
        except IntegrityError as exc:
            if commit:
                self.db.rollback()
            err_msg = str(exc).lower()
            if "refund" in err_msg or "reference_no" in err_msg or "uq_wallet_tx" in err_msg or "unique" in err_msg:
                raise ConflictException("Duplicate wallet credit detected") from exc
            raise

        return wallet, tx

    def apply_wallet_debit(
        self,
        tenant_id: int,
        customer_id: int,
        amount: Decimal,
        *,
        reference_no: str,
        remarks: Optional[str] = None,
        invoice_id: Optional[int] = None,
        order_id: Optional[int] = None,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
        commit: bool = False,
        enforce_store_access: bool = True,
    ) -> tuple[CustomerWallet, WalletTransaction]:
        amt_dec = Decimal(str(amount)).quantize(Decimal("0.01"))
        if amt_dec <= Decimal("0.00"):
            raise AppException("Wallet debit amount must be greater than zero", status_code=422)

        ref_clean = (reference_no or "").strip()
        if not ref_clean:
            raise AppException("Wallet transaction reference_no is required", status_code=422)

        if user is not None and enforce_store_access:
            self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)

        wallet = (
            self.db.query(CustomerWallet)
            .populate_existing()
            .join(Customer, Customer.id == CustomerWallet.customer_id)
            .filter(
                CustomerWallet.customer_id == customer_id,
                Customer.tenant_id == tenant_id,
            )
            .with_for_update()
            .first()
        )
        if not wallet:
            # Verify customer belongs to tenant to distinguish 404 vs zero-balance 422
            cust_exists = (
                self.db.query(Customer.id)
                .filter(Customer.id == customer_id, Customer.tenant_id == tenant_id)
                .first()
            )
            if not cust_exists:
                raise NotFoundException("Customer not found")
            raise AppException("Insufficient wallet balance (Available: Rs.0.00, Required: Rs.{:.2f})".format(amt_dec), status_code=422)

        if wallet.tenant_id is None:
            wallet.tenant_id = tenant_id

        dup_ref = (
            self.db.query(WalletTransaction)
            .join(CustomerWallet, CustomerWallet.id == WalletTransaction.wallet_id)
            .join(Customer, Customer.id == CustomerWallet.customer_id)
            .filter(
                Customer.tenant_id == tenant_id,
                WalletTransaction.transaction_type == "DEBIT",
                WalletTransaction.reference_no == ref_clean,
            )
            .with_for_update()
            .first()
        )
        if dup_ref:
            raise ConflictException("Reference number already exists")

        current_balance = Decimal(str(wallet.current_balance or 0)).quantize(Decimal("0.01"))
        available_balance, expired_balance = self.compute_wallet_expiry_balances(wallet, lock_transactions=True)
        if current_balance < amt_dec or available_balance < amt_dec:
            if expired_balance > Decimal("0.00"):
                raise AppException(
                    f"Insufficient spendable wallet balance (Available: Rs.{available_balance:.2f}, Expired: Rs.{expired_balance:.2f}, Required: Rs.{amt_dec:.2f})",
                    status_code=422,
                )
            raise AppException(
                f"Insufficient wallet balance (Available: Rs.{min(max(Decimal('0.00'), current_balance), available_balance):.2f}, Required: Rs.{amt_dec:.2f})",
                status_code=422,
            )

        wallet.current_balance = current_balance - amt_dec
        tx = WalletTransaction(
            tenant_id=tenant_id,
            wallet_id=wallet.id,
            invoice_id=invoice_id,
            order_id=order_id,
            transaction_type="DEBIT",
            amount=amt_dec,
            reference_no=ref_clean[:100],
            remarks=(remarks or "Wallet debit")[:255],
        )
        try:
            if commit:
                self.db.add(tx)
                self.db.commit()
                self.db.refresh(wallet)
                self.db.refresh(tx)
            else:
                with self.db.begin_nested():
                    self.db.add(tx)
                    self.db.flush()
        except IntegrityError as exc:
            if commit:
                self.db.rollback()
            err_msg = str(exc).lower()
            if "reference_no" in err_msg or "uq_wallet_tx" in err_msg or "unique" in err_msg:
                raise ConflictException("Reference number already exists") from exc
            raise

        return wallet, tx

    def credit_wallet(
        self,
        tenant_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        wallet, transaction = self.apply_wallet_credit(
            tenant_id=tenant_id,
            customer_id=data.customer_id,
            amount=Decimal(str(data.amount)),
            reference_no=data.reference_no,
            remarks=getattr(data, "remarks", None),
            user=user,
            store_id=store_id,
            commit=True,
        )

        return {
            "id": transaction.id,
            "customer_id": data.customer_id,
            "amount": float(data.amount),
            "reference_no": data.reference_no,
            "remarks": data.remarks,
            "balance": float(wallet.current_balance),
            "current_balance": float(wallet.current_balance),
        }

    def debit_wallet(
        self,
        tenant_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        try:
            wallet, transaction = self.apply_wallet_debit(
                tenant_id=tenant_id,
                customer_id=data.customer_id,
                amount=Decimal(str(data.amount)),
                reference_no=data.reference_no,
                remarks=getattr(data, "remarks", None),
                user=user,
                store_id=store_id,
                commit=True,
            )
        except AppException as exc:
            if "Insufficient wallet balance" in str(exc.detail):
                raise AppException("Insufficient wallet balance") from exc
            raise

        return {
            "id": transaction.id,
            "customer_id": data.customer_id,
            "amount": float(data.amount),
            "reference_no": data.reference_no,
            "remarks": data.remarks,
            "balance": float(wallet.current_balance),
            "current_balance": float(wallet.current_balance),
        }

    def get_wallet_transactions(
        self,
        tenant_id: int,
        customer_id: int,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        wallet = self.get_wallet(tenant_id, customer_id, user=user, store_id=store_id)
        query = (
            self.db.query(WalletTransaction)
            .filter(WalletTransaction.wallet_id == wallet.id)
            .order_by(WalletTransaction.created_at.desc())
        )
        if page is not None and page_size is not None:
            query = query.offset((page - 1) * page_size).limit(page_size)
        elif page_size is not None:
            query = query.limit(page_size)

        transactions = query.all()
        if not transactions:
            return {
                "success": True,
                "message": "No wallet transactions found for this customer",
                "data": [],
            }
        return transactions

    def get_loyalty_settings(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ) -> dict:
        from app.models.tenant import Tenant

        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view loyalty settings for another store",
            )
            if user is not None
            else store_id
        )

        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")

        raw_settings = tenant.settings if isinstance(tenant.settings, dict) else {}
        loyalty_cfg = dict(raw_settings.get("loyalty") or {})
        if effective_store_id is not None:
            by_store = raw_settings.get("loyalty_by_store") or {}
            if isinstance(by_store, dict) and str(effective_store_id) in by_store:
                loyalty_cfg.update(by_store[str(effective_store_id)] or {})

        return {
            "enabled": bool(loyalty_cfg.get("enabled", True)),
            "earn_amount_per_point": Decimal(str(loyalty_cfg.get("earn_amount_per_point", "100.00"))),
            "redeem_value_per_point": Decimal(str(loyalty_cfg.get("redeem_value_per_point", "0.10"))),
            "min_redeem_points": int(loyalty_cfg.get("min_redeem_points", 10)),
            "max_redeem_percent": Decimal(str(loyalty_cfg.get("max_redeem_percent", "100.00"))),
            "expiry_days": loyalty_cfg.get("expiry_days"),
            "store_id": effective_store_id,
        }

    def update_loyalty_settings(
        self,
        tenant_id: int,
        data: Any,
        user: Optional[Any] = None,
    ) -> dict:
        from sqlalchemy.orm.attributes import flag_modified
        from app.models.tenant import Tenant

        target_store_id = getattr(data, "store_id", None)
        if user is not None and target_store_id is not None:
            target_store_id = resolve_authorized_store_id(
                self.db,
                user,
                target_store_id,
                allow_tenant_default=False,
                cross_store_msg="Access denied: cannot update loyalty settings for another store",
            )

        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")

        settings_dict = dict(tenant.settings) if isinstance(tenant.settings, dict) else {}
        payload = data.model_dump(exclude_unset=True)
        payload.pop("store_id", None)

        serializable = {
            k: (str(v) if isinstance(v, Decimal) else v)
            for k, v in payload.items()
        }

        if target_store_id is not None:
            by_store = dict(settings_dict.get("loyalty_by_store") or {})
            store_cfg = dict(by_store.get(str(target_store_id)) or {})
            store_cfg.update(serializable)
            by_store[str(target_store_id)] = store_cfg
            settings_dict["loyalty_by_store"] = by_store
        else:
            global_cfg = dict(settings_dict.get("loyalty") or {})
            global_cfg.update(serializable)
            settings_dict["loyalty"] = global_cfg

        tenant.settings = settings_dict
        flag_modified(tenant, "settings")
        self.db.commit()
        self.db.refresh(tenant)
        return self.get_loyalty_settings(tenant_id, store_id=target_store_id, user=user)

    def earn_loyalty_points(
        self,
        tenant_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
        commit: bool = True,
    ):
        customer = self.get_customer(tenant_id, data.customer_id, user=user, store_id=store_id)

        if data.invoice_id is not None:
            invoice = (
                self.db.query(Invoice)
                .join(Order, Order.id == Invoice.order_id)
                .filter(
                    Invoice.id == data.invoice_id,
                    Invoice.tenant_id == tenant_id,
                )
                .first()
            )
            if not invoice:
                raise NotFoundException("Invoice not found")

            if user is not None:
                enforce_single_store_access(
                    self.db,
                    user,
                    invoice.store_id,
                    active_store_id=store_id,
                    cross_store_msg="Access denied: invoice belongs to another store",
                    not_found_msg="Invoice not found",
                )

            if invoice.order and invoice.order.customer_id is not None and invoice.order.customer_id != data.customer_id:
                raise AppException("Invoice belongs to a different customer", status_code=422)

        current_points = customer.loyalty_points or 0
        new_balance = current_points + data.points
        customer.loyalty_points = new_balance

        loyalty = LoyaltyPoint(
            customer_id=data.customer_id,
            invoice_id=data.invoice_id,
            points_earned=data.points,
            points_redeemed=0,
            balance_points=new_balance,
            reason=data.reason,
        )

        try:
            self.db.add(loyalty)
            if commit:
                self.db.commit()
                self.db.refresh(loyalty)
            else:
                self.db.flush()
        except IntegrityError:
            if commit:
                self.db.rollback()
            raise

        return loyalty

    def redeem_loyalty_points(
        self,
        tenant_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
        invoice_id: Optional[int] = None,
        commit: bool = True,
    ):
        customer = self.get_customer(tenant_id, data.customer_id, user=user, store_id=store_id)
        current_points = customer.loyalty_points or 0

        if current_points < data.points:
            raise AppException("Insufficient loyalty points")

        new_balance = current_points - data.points
        customer.loyalty_points = new_balance

        loyalty = LoyaltyPoint(
            customer_id=data.customer_id,
            invoice_id=invoice_id,
            points_earned=0,
            points_redeemed=data.points,
            balance_points=new_balance,
            reason=getattr(data, "reason", None) or "Redemption",
        )

        try:
            self.db.add(loyalty)
            if commit:
                self.db.commit()
                self.db.refresh(loyalty)
            else:
                self.db.flush()
        except IntegrityError:
            if commit:
                self.db.rollback()
            raise

        return loyalty

    def get_loyalty(
        self,
        tenant_id: int,
        customer_id: int,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        loyalty = (
            self.db.query(LoyaltyPoint)
            .filter(LoyaltyPoint.customer_id == customer_id)
            .order_by(LoyaltyPoint.created_at.desc())
            .first()
        )
        if loyalty is None:
            raise NotFoundException("No loyalty record found")

        return loyalty

    def get_loyalty_history(
        self,
        tenant_id: int,
        customer_id: int,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        query = (
            self.db.query(LoyaltyPoint)
            .filter(LoyaltyPoint.customer_id == customer_id)
            .order_by(LoyaltyPoint.created_at.desc())
        )
        if page is not None and page_size is not None:
            query = query.offset((page - 1) * page_size).limit(page_size)
        elif page_size is not None:
            query = query.limit(page_size)

        history = query.all()
        if not history:
            return {
                "success": True,
                "message": "No loyalty history found for this customer",
                "data": [],
            }
        return history

    def get_loyalty_stats(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ) -> dict:
        store_id = self._resolve_store_scope(user=user, store_id=store_id)
        store_cust_subq = self._store_customer_subquery(tenant_id, store_id) if store_id is not None else None
        now = datetime.now(timezone.utc)
        start_of_week = now - timedelta(days=now.weekday())
        start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        # 1. Active loyalty members
        active_q = self.db.query(func.count(Customer.id)).filter(
            Customer.tenant_id == tenant_id,
            Customer.status == "active",
            Customer.loyalty_points > 0,
        )
        if store_cust_subq is not None:
            active_q = active_q.filter(Customer.id.in_(store_cust_subq))
        active_members = active_q.scalar() or 0

        # 2. New members this week
        new_q = self.db.query(func.count(Customer.id)).filter(
            Customer.tenant_id == tenant_id,
            Customer.status == "active",
            Customer.loyalty_points > 0,
            Customer.created_at >= start_of_week,
        )
        if store_cust_subq is not None:
            new_q = new_q.filter(Customer.id.in_(store_cust_subq))
        new_members_this_week = new_q.scalar() or 0

        # 3. Points in circulation & liability
        points_q = self.db.query(func.coalesce(func.sum(Customer.loyalty_points), 0)).filter(
            Customer.tenant_id == tenant_id,
            Customer.status == "active",
        )
        if store_cust_subq is not None:
            points_q = points_q.filter(Customer.id.in_(store_cust_subq))
        points_in_circulation = points_q.scalar() or 0
        points_liability = (Decimal(str(points_in_circulation)) * Decimal("0.10")).quantize(Decimal("0.01"))

        # 4. Points redeemed this month
        redeemed_q = (
            self.db.query(func.coalesce(func.sum(LoyaltyPoint.points_redeemed), 0))
            .join(Customer, Customer.id == LoyaltyPoint.customer_id)
            .filter(
                Customer.tenant_id == tenant_id,
                LoyaltyPoint.created_at >= start_of_month,
            )
        )
        if store_cust_subq is not None:
            redeemed_q = redeemed_q.filter(Customer.id.in_(store_cust_subq))
        points_redeemed_this_month = redeemed_q.scalar() or 0
        amount_saved = (Decimal(str(points_redeemed_this_month)) * Decimal("0.10")).quantize(Decimal("0.01"))

        # 5. Average spend per member bill
        avg_member_q = (
            self.db.query(func.coalesce(func.avg(Invoice.total_amount), Decimal("0.00")))
            .join(Order, Order.id == Invoice.order_id)
            .join(Customer, Customer.id == Order.customer_id)
            .filter(
                Invoice.tenant_id == tenant_id,
                Customer.loyalty_points > 0,
            )
        )
        if store_id is not None:
            avg_member_q = avg_member_q.filter(Order.store_id == store_id)
        avg_spend_member = avg_member_q.scalar() or Decimal("0.00")

        avg_non_member_q = (
            self.db.query(func.coalesce(func.avg(Invoice.total_amount), Decimal("0.00")))
            .outerjoin(Order, Order.id == Invoice.order_id)
            .outerjoin(Customer, Customer.id == Order.customer_id)
            .filter(
                Invoice.tenant_id == tenant_id,
                or_(Order.customer_id.is_(None), Customer.loyalty_points == 0),
            )
        )
        if store_id is not None:
            avg_non_member_q = avg_non_member_q.filter(or_(Invoice.store_id == store_id, Order.store_id == store_id))
        avg_spend_non_member = avg_non_member_q.scalar() or Decimal("0.00")

        multiplier = Decimal("1.0")
        if avg_spend_non_member and Decimal(str(avg_spend_non_member)) > Decimal("0.00") and Decimal(str(avg_spend_member)) > Decimal("0.00"):
            multiplier = (Decimal(str(avg_spend_member)) / Decimal(str(avg_spend_non_member))).quantize(Decimal("0.1"))

        return {
            "active_members": int(active_members),
            "new_members_this_week": int(new_members_this_week),
            "points_in_circulation": int(points_in_circulation),
            "points_liability_amount": points_liability,
            "points_redeemed_this_month": int(points_redeemed_this_month),
            "amount_saved_this_month": amount_saved,
            "avg_spend_per_member_bill": Decimal(str(avg_spend_member)).quantize(Decimal("0.01")),
            "member_spend_multiplier": multiplier,
        }

    def list_loyalty_customers(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        search: Optional[str] = None,
        min_points: Optional[int] = None,
        store_id: Optional[int] = None,
        user=None,
    ) -> dict:
        store_id = self._resolve_store_scope(user=user, store_id=store_id)
        query = self.db.query(Customer).filter(
            Customer.tenant_id == tenant_id,
            Customer.status == "active",
        )
        if store_id is not None:
            query = query.filter(Customer.id.in_(self._store_customer_subquery(tenant_id, store_id)))

        if min_points is not None:
            query = query.filter(Customer.loyalty_points >= min_points)

        if search:
            clean_search = search.strip()
            query = query.filter(
                or_(
                    Customer.name.ilike(f"%{clean_search}%"),
                    Customer.phone.ilike(f"%{clean_search}%"),
                    Customer.email.ilike(f"%{clean_search}%"),
                )
            )

        total = query.count()
        customers = (
            query.order_by(Customer.loyalty_points.desc(), Customer.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        items = []
        for c in customers:
            pts = c.loyalty_points or 0
            if pts >= 5000:
                tier = "Platinum Tier"
            elif pts >= 1000:
                tier = "Gold Tier"
            else:
                tier = "Silver Tier"

            items.append({
                "customer_id": c.id,
                "customer_name": c.name,
                "phone": c.phone,
                "email": c.email,
                "loyalty_points": pts,
                "tier": tier,
                "created_at": c.created_at,
                "updated_at": c.updated_at,
            })

        return {
            "success": True,
            "message": "Loyalty customers retrieved successfully",
            "data": items,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def update_loyalty_points(
        self,
        tenant_id: int,
        customer_id: int,
        new_points: int,
        reason: str,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> LoyaltyPoint:
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        old_balance = customer.loyalty_points or 0
        diff = new_points - old_balance

        customer.loyalty_points = new_points

        points_earned = diff if diff > 0 else 0
        points_redeemed = -diff if diff < 0 else 0

        loyalty_entry = LoyaltyPoint(
            customer_id=customer_id,
            points_earned=points_earned,
            points_redeemed=points_redeemed,
            balance_points=new_points,
            reason=reason,
        )

        self.db.add(loyalty_entry)
        self.db.commit()
        self.db.refresh(loyalty_entry)
        return loyalty_entry

    def delete_loyalty_points(
        self,
        tenant_id: int,
        customer_id: int,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> dict:
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        old_balance = customer.loyalty_points or 0

        customer.loyalty_points = 0

        if old_balance > 0:
            reset_entry = LoyaltyPoint(
                customer_id=customer_id,
                points_earned=0,
                points_redeemed=old_balance,
                balance_points=0,
                reason="Loyalty points balance reset by administrator",
            )
            self.db.add(reset_entry)

        self.db.commit()
        return {
            "customer_id": customer_id,
            "loyalty_points": 0,
        }

    def _validate_communication_target(self, customer: Customer, comm_type: str) -> None:
        """Verify customer is active, reachable on the channel, and opted in."""
        if (customer.status or "").lower() != "active":
            raise AppException(
                f"Cannot send {comm_type} to {customer.status} customer",
                status_code=422,
            )
        if comm_type == "SMS":
            if not customer.phone:
                raise AppException("Customer does not have a valid phone number", status_code=422)
            if customer.sms_opt_in is False:
                raise AppException("Customer has opted out of SMS communications")
        elif comm_type == "WHATSAPP":
            if not customer.phone:
                raise AppException("Customer does not have a valid phone number", status_code=422)
            if customer.whatsapp_opt_in is False:
                raise AppException("Customer has opted out of WhatsApp communications")
        elif comm_type == "EMAIL" and not customer.email:
            raise AppException("Customer does not have an email address", status_code=422)

    def send_communication(
        self,
        tenant_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        customer = self.get_customer(tenant_id, data.customer_id, user=user, store_id=store_id)
        comm_type = data.communication_type.strip().upper()
        self._validate_communication_target(customer, comm_type)

        communication = CustomerCommunication(
            customer_id=data.customer_id,
            communication_type=comm_type,
            message=data.message.strip(),
            delivery_status="PENDING" if comm_type in ("WHATSAPP", "SMS") else "SENT",
            sent_at=datetime.utcnow(),
        )

        try:
            self.db.add(communication)
            self.db.commit()
            self.db.refresh(communication)
        except IntegrityError:
            self.db.rollback()
            raise

        if comm_type == "WHATSAPP":
            try:
                from app.tasks.whatsapp_tasks import send_whatsapp_message_task
                send_whatsapp_message_task.delay(
                    phone=customer.phone,
                    message=data.message.strip(),
                    tenant_id=tenant_id,
                    communication_id=communication.id,
                )
            except Exception as exc:
                communication.delivery_status = "FAILED"
                self.db.commit()
                raise AppException(
                    f"Could not queue WhatsApp communication: {exc}",
                    status_code=503,
                )
        elif comm_type == "SMS":
            try:
                from app.services.sms_service import SMSService

                effective_store_id = (
                    store_id
                    or getattr(customer, "store_id", None)
                    or getattr(user, "store_id", None)
                )
                SMSService(self.db).queue_custom_sms(
                    tenant_id=tenant_id,
                    phone=customer.phone,
                    message_text=data.message.strip(),
                    store_id=effective_store_id,
                    customer_id=customer.id,
                    communication_id=communication.id,
                    message_type="custom",
                    raise_on_queue_error=True,
                )
            except Exception as exc:
                communication.delivery_status = "FAILED"
                self.db.commit()
                if isinstance(exc, AppException):
                    raise
                raise AppException(
                    f"Could not queue SMS communication: {exc}",
                    status_code=503,
                )

        return communication

    def get_communications(
        self,
        tenant_id: int,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ):
        effective_store_id = self._resolve_store_scope(user=user, store_id=store_id)
        query = (
            self.db.query(CustomerCommunication)
            .join(Customer, Customer.id == CustomerCommunication.customer_id)
            .filter(Customer.tenant_id == tenant_id)
        )
        if effective_store_id is not None:
            query = query.filter(
                CustomerCommunication.customer_id.in_(
                    self._store_customer_subquery(tenant_id, effective_store_id)
                )
            )
        query = query.order_by(CustomerCommunication.sent_at.desc())
        if page is not None and page_size is not None:
            query = query.offset((page - 1) * page_size).limit(page_size)
        elif page_size is not None:
            query = query.limit(page_size)
        return query.all()

    def get_communications_by_type(
        self,
        tenant_id: int,
        communication_type: str,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ):
        effective_store_id = self._resolve_store_scope(user=user, store_id=store_id)
        query = (
            self.db.query(CustomerCommunication)
            .join(Customer, Customer.id == CustomerCommunication.customer_id)
            .filter(
                Customer.tenant_id == tenant_id,
                CustomerCommunication.communication_type == communication_type.strip().upper(),
            )
        )
        if effective_store_id is not None:
            query = query.filter(
                CustomerCommunication.customer_id.in_(
                    self._store_customer_subquery(tenant_id, effective_store_id)
                )
            )
        query = query.order_by(CustomerCommunication.sent_at.desc())
        if page is not None and page_size is not None:
            query = query.offset((page - 1) * page_size).limit(page_size)
        elif page_size is not None:
            query = query.limit(page_size)
        return query.all()

    def create_referral(
        self,
        tenant_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        self.get_customer(tenant_id, data.customer_id, user=user, store_id=store_id)

        if data.referred_customer_id is not None:
            if data.referred_customer_id == data.customer_id:
                raise AppException("Customer cannot refer themselves", status_code=422)

            self.get_customer(tenant_id, data.referred_customer_id, user=user, store_id=store_id)
            existing = (
                self.db.query(CustomerReferral)
                .filter(
                    CustomerReferral.customer_id == data.customer_id,
                    CustomerReferral.referred_customer_id == data.referred_customer_id,
                )
                .first()
            )
            if existing:
                raise ConflictException("Referral already exists for this customer")

            already_referred = (
                self.db.query(CustomerReferral)
                .join(Customer, Customer.id == CustomerReferral.customer_id)
                .filter(
                    Customer.tenant_id == tenant_id,
                    CustomerReferral.referred_customer_id == data.referred_customer_id,
                )
                .first()
            )
            if already_referred:
                raise ConflictException("Referred customer has already been referred")

        custom_code = getattr(data, "referral_code", None)
        if custom_code and str(custom_code).strip():
            code = str(custom_code).strip().upper()
            if data.referred_customer_id is not None:
                existing_ref = (
                    self.db.query(CustomerReferral)
                    .join(Customer, Customer.id == CustomerReferral.customer_id)
                    .filter(
                        Customer.tenant_id == tenant_id,
                        CustomerReferral.referral_code == code,
                    )
                    .first()
                )
                if not existing_ref:
                    raise AppException("Invalid referral code", status_code=422)
                if existing_ref.customer_id != data.customer_id:
                    raise AppException(
                        "Referral code does not belong to this customer",
                        status_code=422,
                    )
                if existing_ref.referred_customer_id is not None:
                    raise ConflictException("Referral code has already been used")

                existing_ref.referred_customer_id = data.referred_customer_id
                existing_ref.reward_amount = 100
                try:
                    self.db.commit()
                    self.db.refresh(existing_ref)
                except IntegrityError as exc:
                    self.db.rollback()
                    err_msg = str(exc).lower()
                    if "referral_code" in err_msg or "unique" in err_msg:
                        raise ConflictException("Referral already exists for this customer")
                    raise
                return existing_ref

            existing_code = (
                self.db.query(CustomerReferral)
                .filter(CustomerReferral.referral_code == code)
                .first()
            )
            if existing_code:
                raise ConflictException("Referral code already exists")
        else:
            code = f"REF-{uuid.uuid4().hex[:8].upper()}"
            for _ in range(5):
                existing_code = (
                    self.db.query(CustomerReferral)
                    .filter(CustomerReferral.referral_code == code)
                    .first()
                )
                if not existing_code:
                    break
                code = f"REF-{uuid.uuid4().hex[:8].upper()}"

        referral = CustomerReferral(
            customer_id=data.customer_id,
            referred_customer_id=data.referred_customer_id,
            referral_code=code,
            reward_amount=100 if data.referred_customer_id is not None else 0,
        )

        try:
            self.db.add(referral)
            self.db.commit()
            self.db.refresh(referral)
        except IntegrityError as exc:
            self.db.rollback()
            err_msg = str(exc).lower()
            if "referral_code" in err_msg or "unique" in err_msg:
                raise ConflictException("Referral already exists for this customer")
            raise

        return referral

    def get_referrals(
        self,
        tenant_id: int,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ):
        effective_store_id = self._resolve_store_scope(user=user, store_id=store_id)
        query = (
            self.db.query(CustomerReferral)
            .join(Customer, Customer.id == CustomerReferral.customer_id)
            .filter(Customer.tenant_id == tenant_id)
        )
        if effective_store_id is not None:
            store_cust_subq = self._store_customer_subquery(tenant_id, effective_store_id)
            query = query.filter(CustomerReferral.customer_id.in_(store_cust_subq))
        query = query.order_by(CustomerReferral.created_at.desc())
        if page is not None and page_size is not None:
            query = query.offset((page - 1) * page_size).limit(page_size)
        elif page_size is not None:
            query = query.limit(page_size)
        return query.all()

    def create_note(
        self,
        tenant_id: int,
        data,
        user_id: int | None = None,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        if data.customer_id is None:
            raise AppException("Customer ID is required", status_code=422)

        self.get_customer(tenant_id, data.customer_id, user=user, store_id=store_id)

        note = CustomerNote(
            customer_id=data.customer_id,
            note=data.note.strip(),
            created_by=user_id,
        )

        try:
            self.db.add(note)
            self.db.commit()
            self.db.refresh(note)
        except IntegrityError:
            self.db.rollback()
            raise

        return note

    def get_notes(
        self,
        tenant_id: int,
        customer_id: int | None = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ):
        effective_store_id = self._resolve_store_scope(user=user, store_id=store_id)
        if customer_id is not None:
            self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)

        query = (
            self.db.query(CustomerNote)
            .join(Customer, Customer.id == CustomerNote.customer_id)
            .filter(Customer.tenant_id == tenant_id)
        )

        if customer_id is not None:
            query = query.filter(CustomerNote.customer_id == customer_id)
        elif effective_store_id is not None:
            query = query.filter(
                CustomerNote.customer_id.in_(
                    self._store_customer_subquery(tenant_id, effective_store_id)
                )
            )

        query = query.order_by(CustomerNote.created_at.desc())
        if page is not None and page_size is not None:
            query = query.offset((page - 1) * page_size).limit(page_size)
        elif page_size is not None:
            query = query.limit(page_size)

        notes = query.all()

        if customer_id is not None and not notes:
            return {
                "success": True,
                "message": "No notes found for this customer",
                "data": [],
            }

        return notes

    def send_campaign(
        self,
        tenant_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ):
        if not data.customer_ids:
            raise AppException("customer_ids cannot be empty")

        comm_type = data.communication_type.strip().upper()
        if comm_type not in ("SMS", "WHATSAPP", "EMAIL"):
            raise AppException("Invalid communication type")

        sent_count = 0
        failed_count = 0

        for customer_id in data.customer_ids:
            customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
            if comm_type == "SMS" and getattr(customer, "sms_opt_in", True) is False:
                failed_count += 1
                continue
            if comm_type == "WHATSAPP" and getattr(customer, "whatsapp_opt_in", True) is False:
                failed_count += 1
                continue
            if comm_type in ("WHATSAPP", "SMS") and not customer.phone:
                failed_count += 1
                continue

            communication = CustomerCommunication(
                customer_id=customer_id,
                communication_type=comm_type,
                message=data.message.strip(),
                delivery_status="PENDING" if comm_type in ("WHATSAPP", "SMS") else "SENT",
            )
            self.db.add(communication)
            self.db.flush()

            if comm_type == "WHATSAPP":
                try:
                    from app.tasks.whatsapp_tasks import send_whatsapp_message_task
                    send_whatsapp_message_task.delay(
                        phone=customer.phone,
                        message=data.message.strip(),
                        tenant_id=tenant_id,
                        communication_id=communication.id,
                    )
                    sent_count += 1
                except Exception:
                    communication.delivery_status = "FAILED"
                    failed_count += 1
            elif comm_type == "SMS":
                try:
                    from app.services.sms_service import SMSService

                    SMSService(self.db).queue_custom_sms(
                        tenant_id=tenant_id,
                        phone=customer.phone,
                        message_text=data.message.strip(),
                        store_id=(
                            store_id
                            or getattr(customer, "store_id", None)
                            or getattr(user, "store_id", None)
                        ),
                        customer_id=customer.id,
                        communication_id=communication.id,
                        message_type="custom",
                        raise_on_queue_error=True,
                    )
                    sent_count += 1
                except Exception:
                    communication.delivery_status = "FAILED"
                    failed_count += 1
            else:
                sent_count += 1

        self.db.commit()

        return {
            "campaign_id": data.campaign_id,
            "sent_count": sent_count,
            "failed_count": failed_count,
            "message": "Campaign sent successfully",
            "total_customers": len(data.customer_ids),
        }

    _MIN_VALID_REPORT_DATE = date(2000, 1, 1)

    @classmethod
    def _validate_date_range_bounds(
        cls,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> None:
        """Validate optional from_date/to_date against minimum historical bound, today's IST date, and ordering."""
        today_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        if from_date is not None and from_date < cls._MIN_VALID_REPORT_DATE:
            raise AppException(
                f"from_date cannot be earlier than {cls._MIN_VALID_REPORT_DATE.isoformat()}",
                status_code=422,
            )
        if to_date is not None and to_date < cls._MIN_VALID_REPORT_DATE:
            raise AppException(
                f"to_date cannot be earlier than {cls._MIN_VALID_REPORT_DATE.isoformat()}",
                status_code=422,
            )
        if from_date is not None and from_date > today_ist:
            raise AppException("from_date cannot be a future date", status_code=422)
        if to_date is not None and to_date > today_ist:
            raise AppException("to_date cannot be a future date", status_code=422)
        if from_date is not None and to_date is not None and from_date > to_date:
            raise AppException("from_date cannot be greater than to_date", status_code=422)

    def get_top_customers(
        self,
        tenant_id: int,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        limit: int = 10,
        store_id: Optional[int] = None,
        user=None,
    ):
        self._validate_date_range_bounds(from_date=from_date, to_date=to_date)
        store_id = self._resolve_store_scope(user=user, store_id=store_id)

        valid_order_statuses = [
            OrderStatus.CONFIRMED.value,
            OrderStatus.PROCESSING.value,
            OrderStatus.SHIPPED.value,
            OrderStatus.DELIVERED.value,
        ]

        if from_date or to_date:
            order_query = (
                self.db.query(
                    Order.customer_id,
                    func.sum(Order.total_amount).label("period_spend"),
                    func.count(Order.id).label("period_orders"),
                )
                .filter(
                    Order.tenant_id == tenant_id,
                    Order.customer_id.isnot(None),
                    Order.status.in_(valid_order_statuses),
                )
            )
            if store_id is not None:
                order_query = order_query.filter(Order.store_id == store_id)
            if from_date:
                order_query = order_query.filter(Order.created_at >= datetime.combine(from_date, datetime.min.time()))
            if to_date:
                order_query = order_query.filter(Order.created_at <= datetime.combine(to_date, datetime.max.time()))

            order_query = order_query.group_by(Order.customer_id).order_by(func.sum(Order.total_amount).desc()).limit(limit)
            results = order_query.all()
            if results:
                customer_ids = [r[0] for r in results]
                customers_map = {
                    c.id: c
                    for c in self.db.query(Customer)
                    .filter(Customer.id.in_(customer_ids), Customer.tenant_id == tenant_id)
                    .all()
                }
                top_list = []
                for cid, spend, count in results:
                    c = customers_map.get(cid)
                    if c:
                        top_list.append({
                            "id": c.id,
                            "name": c.name,
                            "email": c.email,
                            "phone": c.phone,
                            "customer_id": c.id,
                            "customer_name": c.name,
                            "total_spend": float(spend) if spend else 0.0,
                            "loyalty_points": c.loyalty_points,
                            "status": c.status,
                            "order_count": int(count or 0),
                        })
                return top_list
            return []

        order_stats_q = (
            self.db.query(
                Order.customer_id.label("customer_id"),
                func.coalesce(func.sum(Order.total_amount), 0).label("order_spend"),
                func.count(Order.id).label("order_count"),
            )
            .filter(
                Order.tenant_id == tenant_id,
                Order.customer_id.isnot(None),
                Order.status.in_(valid_order_statuses),
            )
        )
        if store_id is not None:
            order_stats_q = order_stats_q.filter(Order.store_id == store_id)
        order_stats_subq = order_stats_q.group_by(Order.customer_id).subquery()

        stored_spend_expr = func.coalesce(Customer.total_spend, 0)
        order_spend_expr = func.coalesce(order_stats_subq.c.order_spend, 0)
        if store_id is not None:
            rows = (
                self.db.query(
                    Customer,
                    order_spend_expr.label("effective_spend"),
                    func.coalesce(order_stats_subq.c.order_count, 0).label("order_count"),
                )
                .join(order_stats_subq, Customer.id == order_stats_subq.c.customer_id)
                .filter(Customer.tenant_id == tenant_id)
                .order_by(order_spend_expr.desc(), Customer.id.desc())
                .limit(limit)
                .all()
            )
        else:
            effective_spend_expr = case(
                (stored_spend_expr > order_spend_expr, stored_spend_expr),
                else_=order_spend_expr,
            )
            rows = (
                self.db.query(
                    Customer,
                    effective_spend_expr.label("effective_spend"),
                    func.coalesce(order_stats_subq.c.order_count, 0).label("order_count"),
                )
                .outerjoin(order_stats_subq, Customer.id == order_stats_subq.c.customer_id)
                .filter(Customer.tenant_id == tenant_id)
                .order_by(effective_spend_expr.desc(), Customer.id.desc())
                .limit(limit)
                .all()
            )
        return [
            {
                "id": c.id,
                "name": c.name,
                "email": c.email,
                "phone": c.phone,
                "customer_id": c.id,
                "customer_name": c.name,
                "total_spend": float(eff_spend) if eff_spend else 0.0,
                "loyalty_points": c.loyalty_points,
                "status": c.status,
                "order_count": int(ord_cnt or 0),
            }
            for c, eff_spend, ord_cnt in rows
        ]

    def get_retention_report(
        self,
        tenant_id: int,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        store_id: Optional[int] = None,
        user=None,
    ):
        self._validate_date_range_bounds(from_date=from_date, to_date=to_date)
        store_id = self._resolve_store_scope(user=user, store_id=store_id)

        query = self.db.query(Customer).filter(Customer.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(Customer.id.in_(self._store_customer_subquery(tenant_id, store_id)))
        if from_date:
            query = query.filter(Customer.created_at >= datetime.combine(from_date, datetime.min.time()))
        if to_date:
            query = query.filter(Customer.created_at <= datetime.combine(to_date, datetime.max.time()))

        total = query.count()
        active = query.filter(Customer.status == "active").count()
        inactive = query.filter(Customer.status == "inactive").count()

        retention_rate = 0.0
        if total > 0:
            retention_rate = round((active / total) * 100, 2)

        return {
            "total_customers": total,
            "active_customers": active,
            "inactive_customers": inactive,
            "retention_rate": retention_rate,
        }

    def get_lifetime_value(
        self,
        tenant_id: int,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        store_id: Optional[int] = None,
        user=None,
    ):
        self._validate_date_range_bounds(from_date=from_date, to_date=to_date)
        store_id = self._resolve_store_scope(user=user, store_id=store_id)

        query = self.db.query(Customer).filter(Customer.tenant_id == tenant_id)
        if store_id is not None:
            query = query.filter(Customer.id.in_(self._store_customer_subquery(tenant_id, store_id)))
        if from_date:
            query = query.filter(Customer.created_at >= datetime.combine(from_date, datetime.min.time()))
        if to_date:
            query = query.filter(Customer.created_at <= datetime.combine(to_date, datetime.max.time()))

        customers = query.order_by(Customer.total_spend.desc()).all()
        if not customers:
            return []

        customer_ids = [c.id for c in customers]
        order_rows_q = (
            self.db.query(
                Order.customer_id,
                func.coalesce(func.sum(Order.total_amount), Decimal("0.00")),
                func.count(Order.id),
            )
            .filter(
                Order.tenant_id == tenant_id,
                Order.customer_id.in_(customer_ids),
                Order.status.in_([
                    OrderStatus.CONFIRMED.value,
                    OrderStatus.PROCESSING.value,
                    OrderStatus.SHIPPED.value,
                    OrderStatus.DELIVERED.value,
                ]),
            )
        )
        if store_id is not None:
            order_rows_q = order_rows_q.filter(Order.store_id == store_id)
        order_rows = order_rows_q.group_by(Order.customer_id).all()
        order_stats = {cid: (Decimal(str(s or "0.00")), int(cnt or 0)) for cid, s, cnt in order_rows}

        result = []
        for customer in customers:
            ord_spend, ord_count = order_stats.get(customer.id, (Decimal("0.00"), 0))
            if store_id is not None:
                ltv = ord_spend.quantize(Decimal("0.01"))
            else:
                stored_spend = Decimal(str(customer.total_spend or 0))
                ltv = max(stored_spend, ord_spend).quantize(Decimal("0.01"))
            result.append({
                "customer_id": customer.id,
                "customer_name": customer.name,
                "total_spend": float(ltv),
                "loyalty_points": customer.loyalty_points,
                "lifetime_value": ltv,
                "total_orders": ord_count,
            })
        result.sort(key=lambda item: item["total_spend"], reverse=True)
        return result

    def get_loyalty_report(
        self,
        tenant_id: int,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        store_id: Optional[int] = None,
        user=None,
    ):
        self._validate_date_range_bounds(from_date=from_date, to_date=to_date)
        store_id = self._resolve_store_scope(user=user, store_id=store_id)

        query = (
            self.db.query(LoyaltyPoint)
            .join(Customer, Customer.id == LoyaltyPoint.customer_id)
            .filter(Customer.tenant_id == tenant_id)
        )
        if store_id is not None:
            query = query.filter(Customer.id.in_(self._store_customer_subquery(tenant_id, store_id)))
        if from_date:
            query = query.filter(LoyaltyPoint.created_at >= datetime.combine(from_date, datetime.min.time()))
        if to_date:
            query = query.filter(LoyaltyPoint.created_at <= datetime.combine(to_date, datetime.max.time()))

        loyalty = query.all()
        result = []
        for item in loyalty:
            result.append({
                "customer_id": item.customer_id,
                "customer_name": item.customer.name,
                "points_earned": item.points_earned,
                "points_redeemed": item.points_redeemed,
                "balance_points": item.balance_points,
            })
        return result

    def export_directory(
        self,
        tenant_id: int,
        status="all",
        format="excel",
        store_id: Optional[int] = None,
        user=None,
    ):
        if status not in {"all", "active", "inactive"}:
            raise AppException(
                "Invalid status filter. Allowed: all, active, inactive",
                status_code=422,
            )
        if format not in {"excel", "pdf"}:
            raise AppException(
                "Invalid export format. Allowed: excel, pdf",
                status_code=422,
            )

        store_id = self._resolve_store_scope(user=user, store_id=store_id)
        customers = get_customers_for_export(
            self.db,
            tenant_id,
            status,
            store_id=store_id,
        )
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        if format == "excel":
            return self._create_excel(customers, branding=branding, store_id=store_id, status=status, tenant_id=tenant_id)
        return self._create_pdf(customers, branding=branding, store_id=store_id, status=status, tenant_id=tenant_id)

    def export_directory_preview_png(
        self,
        tenant_id: int,
        status: str = "all",
        format: str = "excel",
        store_id: Optional[int] = None,
        user=None,
    ) -> bytes:
        """Render a visual PNG table preview of the customer directory export."""
        if status not in {"all", "active", "inactive"}:
            raise AppException(
                "Invalid status filter. Allowed: all, active, inactive",
                status_code=422,
            )
        if format not in {"excel", "pdf"}:
            raise AppException(
                "Invalid export format. Allowed: excel, pdf",
                status_code=422,
            )

        store_id = self._resolve_store_scope(user=user, store_id=store_id)
        customers = get_customers_for_export(self.db, tenant_id, status, store_id=store_id)
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        return self._create_directory_preview_png(
            customers,
            status=status,
            source_format=format,
            branding=branding,
        )

    @staticmethod
    def _load_preview_fonts():
        from PIL import ImageFont

        for bold_name, reg_name in (
            ("DejaVuSans-Bold.ttf", "DejaVuSans.ttf"),
            ("arialbd.ttf", "arial.ttf"),
        ):
            try:
                return (
                    ImageFont.truetype(bold_name, 20),
                    ImageFont.truetype(bold_name, 13),
                    ImageFont.truetype(reg_name, 13),
                    ImageFont.truetype(reg_name, 12),
                )
            except Exception:
                continue
        default_font = ImageFont.load_default()
        return default_font, default_font, default_font, default_font

    def _create_directory_preview_png(
        self,
        customers,
        status: str = "all",
        source_format: str = "excel",
        branding: Any = None,
    ) -> bytes:
        from PIL import Image, ImageDraw

        width = 980
        padding = 24
        max_preview_rows = 25
        preview_rows = list(customers[:max_preview_rows])
        row_h = 30
        header_h = 84
        table_head_h = 34
        body_rows = max(len(preview_rows), 1)
        footer_h = 40 if len(customers) > max_preview_rows else 20
        height = padding * 2 + header_h + table_head_h + (body_rows * row_h) + footer_h

        img = Image.new("RGB", (width, height), color=(255, 255, 255))
        draw = ImageDraw.Draw(img)
        font_title, font_bold, font_reg, font_small = self._load_preview_fonts()

        draw.rectangle([(8, 8), (width - 9, height - 9)], outline=(210, 214, 220), width=1)

        y = padding
        biz_prefix = f"{branding.business_name} - " if getattr(branding, "business_name", None) else ""
        draw.text((padding, y), f"{biz_prefix}CUSTOMER DIRECTORY PREVIEW", font=font_title, fill=(24, 34, 48))
        y += 30
        subtitle = (
            f"Status: {status.upper()}   |   Format: {source_format.upper()}   |   "
            f"Total Customers: {len(customers)}"
        )
        draw.text((padding, y), subtitle, font=font_small, fill=(95, 108, 125))
        y += 32

        cols = [
            ("ID", 60),
            ("Name", 220),
            ("Email", 260),
            ("Phone", 150),
            ("Status", 110),
            ("Points", 132),
        ]
        table_left = padding
        table_right = width - padding

        # Table header
        draw.rectangle([(table_left, y), (table_right, y + table_head_h)], fill=(45, 58, 75))
        cx = table_left + 10
        for label, col_w in cols:
            draw.text((cx, y + 9), label, font=font_bold, fill=(255, 255, 255))
            cx += col_w
        y += table_head_h

        if not preview_rows:
            draw.rectangle([(table_left, y), (table_right, y + row_h)], fill=(248, 250, 252), outline=(226, 232, 240))
            draw.text((table_left + 14, y + 8), f"No customers found for status '{status}'.", font=font_reg, fill=(100, 116, 139))
            y += row_h
        else:
            for idx, customer in enumerate(preview_rows):
                bg = (255, 255, 255) if idx % 2 == 0 else (246, 248, 250)
                draw.rectangle([(table_left, y), (table_right, y + row_h)], fill=bg, outline=(226, 232, 240))
                values = [
                    str(customer.id),
                    str(customer.name or "")[:24],
                    str(customer.email or "-")[:29],
                    str(customer.phone or "-")[:16],
                    str(customer.status or "-"),
                    str(customer.loyalty_points or 0),
                ]
                cx = table_left + 10
                for (_, col_w), val in zip(cols, values):
                    draw.text((cx, y + 8), val, font=font_reg, fill=(30, 41, 59))
                    cx += col_w
                y += row_h

        if len(customers) > max_preview_rows:
            draw.text(
                (padding, y + 10),
                f"Showing first {max_preview_rows} of {len(customers)} customers. Use mode='download' for complete file.",
                font=font_small,
                fill=(100, 116, 139),
            )

        out = BytesIO()
        img.save(out, format="PNG")
        out.seek(0)
        return out.getvalue()

    def _create_excel(
        self,
        customers,
        branding: Any = None,
        store_id: Optional[int] = None,
        status: str = "all",
        tenant_id: Optional[int] = None,
    ):
        headers = [
            "ID",
            "Name",
            "Email",
            "Phone",
            "Status",
            "Loyalty Points",
        ]
        rows = [
            [
                customer.id,
                customer.name,
                customer.email or "",
                customer.phone or "",
                customer.status,
                customer.loyalty_points or 0,
            ]
            for customer in customers
        ]
        store_name = "All Stores"
        if store_id is not None:
            from app.models.store import Store
            q = self.db.query(Store.name).filter(Store.id == store_id)
            if tenant_id is not None:
                q = q.filter(Store.tenant_id == tenant_id)
            st_obj = q.first()
            if st_obj and st_obj[0]:
                store_name = st_obj[0]

        metadata = {
            "Status Filter": status.capitalize(),
            "Store": store_name,
            "Store ID": str(store_id) if store_id else "All Stores",
            "Total Customers": len(rows),
        }
        return ExcelExportService().export_to_stream(
            sheet_title="Customer Directory",
            headers=headers,
            rows=rows,
            branding=branding,
            metadata=metadata,
        )

    def _create_pdf(
        self,
        customers,
        branding: Any = None,
        store_id: Optional[int] = None,
        status: str = "all",
        tenant_id: Optional[int] = None,
    ):
        headers = ["ID", "Name", "Email", "Phone", "Status", "Points"]
        rows = [
            [
                customer.id,
                customer.name,
                customer.email or "",
                customer.phone or "",
                customer.status or "",
                customer.loyalty_points or 0,
            ]
            for customer in customers
        ]
        active_cnt = sum(1 for c in customers if (c.status or "").lower() == "active")
        inactive_cnt = max(0, len(rows) - active_cnt)
        total_pts = sum(int(c.loyalty_points or 0) for c in customers)
        avg_pts = round(total_pts / len(rows), 1) if rows else 0
        store_name = "All Stores"
        if store_id is not None:
            from app.models.store import Store
            q = self.db.query(Store.name).filter(Store.id == store_id)
            if tenant_id is not None:
                q = q.filter(Store.tenant_id == tenant_id)
            st_obj = q.first()
            if st_obj and st_obj[0]:
                store_name = st_obj[0]

        metadata = {
            "Status Filter": status.capitalize(),
            "Store": store_name,
            "Store ID": str(store_id) if store_id else "All Stores",
            "Total Customers": len(rows),
        }
        kpis = [
            {"label": "Total Customers", "value": len(rows), "icon": "box", "tint": "blue"},
            {"label": "Active Customers", "value": active_cnt, "icon": "layers", "tint": "green"},
            {"label": "Inactive / Blocked", "value": inactive_cnt, "icon": "alert", "tint": "orange"},
            {"label": "Total Loyalty Points", "value": total_pts, "icon": "chart", "tint": "purple"},
        ]
        chart_data = {
            "title": "Customer Status Breakdown",
            "type": "donut",
            "center_label": "Customers",
            "labels": ["Active", "Inactive"],
            "values": [active_cnt, inactive_cnt],
        }
        top_custs = sorted(customers, key=lambda c: int(c.loyalty_points or 0), reverse=True)[:5]
        secondary_chart_data = (
            {
                "title": "Top Customers by Loyalty Points",
                "type": "col",
                "labels": [str(c.name or "Cust")[:12] for c in top_custs],
                "values": [int(c.loyalty_points or 0) for c in top_custs],
            }
            if top_custs
            else None
        )
        key_takeaways = [
            f"{active_cnt} active customer accounts out of {len(rows)} directory records.",
            f"Cumulative loyalty balance is {total_pts:,} points (Avg {avg_pts} pts/customer).",
        ]
        pdf_bytes = DocumentRenderer().render_report_pdf(
            report_title="Customer Directory",
            subtitle="Registered Store Customers, Contact Details & Loyalty Balances",
            metadata=metadata,
            kpis=kpis,
            headers=headers,
            rows=rows,
            branding=branding,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data,
            notes=["Customer records scoped to selected store/tenant filter."] if rows else ["No customers found for the selected filter."],
            key_takeaways=key_takeaways,
            report_type="customers_overview",
        )
        output = BytesIO(pdf_bytes)
        output.seek(0)
        return output

    # --- Enterprise Enhancements: Credit Limits, Khata Ledger, Feedback Analytics & Delete ---

    def update_credit_limit(
        self,
        tenant_id: int,
        customer_id: int,
        credit_limit: Decimal,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Customer:
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        customer.credit_limit = credit_limit
        self.db.commit()
        self.db.refresh(customer)
        return customer

    def record_customer_payment(
        self,
        tenant_id: int,
        customer_id: int,
        data,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> CustomerLedgerEntry:
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        current_balance = Decimal(str(customer.outstanding_balance or Decimal("0.00")))
        payment_amount = Decimal(str(data.amount))
        new_balance = current_balance - payment_amount
        customer.outstanding_balance = new_balance

        # Ensure auditable opening balance entry exists if customer started with non-zero dues
        existing_entries_count = (
            self.db.query(CustomerLedgerEntry)
            .filter(
                CustomerLedgerEntry.tenant_id == tenant_id,
                CustomerLedgerEntry.customer_id == customer.id,
            )
            .count()
        )
        if existing_entries_count == 0 and current_balance != Decimal("0.00"):
            ob_type = "DEBIT" if current_balance > Decimal("0.00") else "CREDIT"
            ob_notes = (
                "Opening balance recorded during customer creation"
                if current_balance > Decimal("0.00")
                else "Opening advance credit recorded during customer creation"
            )
            ob_entry = CustomerLedgerEntry(
                tenant_id=tenant_id,
                customer_id=customer.id,
                entry_type=ob_type,
                amount=abs(current_balance),
                balance_after=current_balance,
                reference_no="OPENING-BALANCE",
                notes=ob_notes,
            )
            self.db.add(ob_entry)
            self.db.flush()

        notes = data.notes or f"Payment received via {data.payment_method}"
        ledger_entry = CustomerLedgerEntry(
            tenant_id=tenant_id,
            customer_id=customer.id,
            entry_type="CREDIT",
            amount=payment_amount,
            balance_after=new_balance,
            reference_no=data.reference_no,
            notes=notes,
        )
        self.db.add(ledger_entry)
        self.db.commit()
        self.db.refresh(customer)
        self.db.refresh(ledger_entry)
        return ledger_entry


    def record_credit_purchase(
        self,
        tenant_id: int,
        customer_id: int,
        amount: Decimal,
        invoice_number: str,
        commit: bool = True,
    ) -> CustomerLedgerEntry:
        customer = self.get_customer(tenant_id, customer_id)
        current_balance = Decimal(str(customer.outstanding_balance or Decimal("0.00")))
        debit_amount = Decimal(str(amount))

        credit_limit = Decimal(str(customer.credit_limit or Decimal("0.00")))
        new_balance = current_balance + debit_amount
        if credit_limit > Decimal("0.00") and new_balance > credit_limit:
            raise AppException(f"Credit limit exceeded: maximum allowed is {credit_limit}, new balance would be {new_balance}")

        customer.outstanding_balance = new_balance
        ledger_entry = CustomerLedgerEntry(
            tenant_id=tenant_id,
            customer_id=customer.id,
            entry_type="DEBIT",
            amount=debit_amount,
            balance_after=new_balance,
            reference_no=invoice_number,
            notes=f"Credit purchase for Invoice #{invoice_number}",
        )
        self.db.add(ledger_entry)
        if commit:
            self.db.commit()
            self.db.refresh(customer)
            self.db.refresh(ledger_entry)
        else:
            self.db.flush()
        return ledger_entry

    @classmethod
    def _validate_ledger_date_range(
        cls,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> None:
        cls._validate_date_range_bounds(from_date=from_date, to_date=to_date)

    def get_customer_ledger(
        self,
        tenant_id: int,
        customer_id: int,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        user=None,
        store_id: Optional[int] = None,
    ) -> CustomerLedgerStatementResponse:
        self._validate_ledger_date_range(from_date=from_date, to_date=to_date)
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        query = (
            self.db.query(CustomerLedgerEntry)
            .filter(
                CustomerLedgerEntry.tenant_id == tenant_id,
                CustomerLedgerEntry.customer_id == customer_id,
            )
        )
        if from_date:
            query = query.filter(CustomerLedgerEntry.created_at >= datetime.combine(from_date, datetime.min.time()))
        if to_date:
            query = query.filter(CustomerLedgerEntry.created_at <= datetime.combine(to_date, datetime.max.time()))

        entries = query.order_by(CustomerLedgerEntry.created_at.asc()).all()

        if (
            not entries
            and from_date is None
            and to_date is None
            and customer.outstanding_balance
            and customer.outstanding_balance != Decimal("0.00")
        ):
            ob_balance = Decimal(str(customer.outstanding_balance))
            ob_type = "DEBIT" if ob_balance > Decimal("0.00") else "CREDIT"
            ob_notes = (
                "Opening balance recorded during customer creation"
                if ob_balance > Decimal("0.00")
                else "Opening advance credit recorded during customer creation"
            )
            ob_entry = CustomerLedgerEntry(
                tenant_id=tenant_id,
                customer_id=customer.id,
                entry_type=ob_type,
                amount=abs(ob_balance),
                balance_after=ob_balance,
                reference_no="OPENING-BALANCE",
                notes=ob_notes,
            )
            self.db.add(ob_entry)
            self.db.commit()
            entries = [ob_entry]

        total_debit = sum((e.amount for e in entries if e.entry_type == "DEBIT"), Decimal("0.00"))
        total_credit = sum((e.amount for e in entries if e.entry_type == "CREDIT"), Decimal("0.00"))

        return CustomerLedgerStatementResponse(
            success=True,
            customer_id=customer.id,
            customer_name=customer.name,
            credit_limit=customer.credit_limit,
            outstanding_balance=customer.outstanding_balance,
            total_debit=total_debit,
            total_credit=total_credit,
            entries=entries,
        )

    def delete_customer(
        self,
        tenant_id: int,
        customer_id: int,
        user=None,
        store_id: Optional[int] = None,
    ) -> dict:
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        if customer.outstanding_balance and customer.outstanding_balance > Decimal("0.00"):
            raise AppException("Cannot deactivate customer with outstanding dues")

        customer.status = "inactive"
        self.db.commit()
        self.db.refresh(customer)
        return {
            "success": True,
            "message": "Customer deactivated successfully",
            "customer_id": customer.id,
        }

    def export_ledger_pdf(
        self,
        tenant_id: int,
        customer_id: int,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        user=None,
        store_id: Optional[int] = None,
    ) -> BytesIO:
        effective_store_id = (
            self._resolve_store_scope(user=user, store_id=store_id)
            if user is not None
            else store_id
        )
        statement = self.get_customer_ledger(
            tenant_id,
            customer_id,
            from_date,
            to_date,
            user=user,
            store_id=effective_store_id,
        )
        customer = self.get_customer(
            tenant_id,
            customer_id,
            user=user,
            store_id=effective_store_id,
        )
        branding_store_id = effective_store_id or getattr(customer, "store_id", None)
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=branding_store_id,
        )

        headers = ["Date", "Type", "Reference", "Notes", "Amount (₹)", "Balance After (₹)"]
        rows = []
        for entry in statement.entries:
            created_str = (
                entry.created_at.strftime("%Y-%m-%d %H:%M")
                if hasattr(entry.created_at, "strftime")
                else str(entry.created_at)[:16]
            )
            rows.append([
                created_str,
                entry.entry_type,
                entry.reference_no or "-",
                entry.notes or "-",
                f"{entry.amount:,.2f}",
                f"{entry.balance_after:,.2f}",
            ])

        store_name = "All Stores"
        if branding_store_id is not None:
            from app.models.store import Store
            st_obj = self.db.query(Store.name).filter(Store.id == branding_store_id, Store.tenant_id == tenant_id).first()
            if st_obj and st_obj[0]:
                store_name = st_obj[0]

        metadata = {
            "Store": store_name,
            "Customer": customer.name,
            "Phone": customer.phone or "N/A",
            "Email": customer.email or "N/A",
            "Period": f"{from_date.isoformat() if from_date else 'Start'} to {to_date.isoformat() if to_date else 'Present'}",
        }
        if getattr(customer, "gstin", None):
            metadata["Customer GSTIN"] = customer.gstin

        kpis = [
            {"label": "Credit Limit", "value": f"₹{statement.credit_limit:,.2f}", "icon": "box", "tint": "blue"},
            {"label": "Total Debit", "value": f"₹{statement.total_debit:,.2f}", "icon": "layers", "tint": "green"},
            {"label": "Total Credit", "value": f"₹{statement.total_credit:,.2f}", "icon": "currency", "tint": "orange"},
            {"label": "Outstanding Balance", "value": f"₹{statement.outstanding_balance:,.2f}", "icon": "chart", "tint": "purple"},
        ]
        chart_data = {
            "title": "Debit vs Credit Mix",
            "type": "donut",
            "center_label": "Ledger",
            "labels": ["Total Debit", "Total Credit"],
            "values": [float(statement.total_debit or 0), float(statement.total_credit or 0)],
        }
        secondary_chart_data = {
            "title": "Account Credit Summary",
            "type": "col",
            "labels": ["Credit Limit", "Debit", "Credit", "Outstanding"],
            "values": [
                float(statement.credit_limit or 0),
                float(statement.total_debit or 0),
                float(statement.total_credit or 0),
                float(statement.outstanding_balance or 0),
            ],
        }
        key_takeaways = [
            f"Customer {customer.name} has an outstanding khata balance of ₹{float(statement.outstanding_balance or 0):,.2f}.",
            f"{len(rows)} ledger entries recorded against credit limit ₹{float(statement.credit_limit or 0):,.2f}.",
        ]
        pdf_bytes = DocumentRenderer().render_report_pdf(
            report_title="Customer Khata / Account Ledger",
            subtitle="Detailed Credit Account Statement, Debits, Payments & Running Balance",
            metadata=metadata,
            kpis=kpis,
            headers=headers,
            rows=rows,
            branding=branding,
            chart_data=chart_data,
            secondary_chart_data=secondary_chart_data,
            notes=["Chronological customer khata statement."] if rows else ["No ledger transactions found."],
            key_takeaways=key_takeaways,
            report_type="customer_ledger",
        )
        output = BytesIO(pdf_bytes)
        output.seek(0)
        return output

    def send_ledger_pdf(
        self,
        tenant_id: int,
        customer_id: int,
        channel: str = "WHATSAPP",
        user=None,
        store_id: Optional[int] = None,
    ) -> dict:
        customer = self.get_customer(tenant_id, customer_id, user=user, store_id=store_id)
        comm_type = channel.strip().upper() if channel else "WHATSAPP"
        self._validate_communication_target(customer, comm_type)

        # Generate the PDF to ensure it builds correctly
        self.export_ledger_pdf(tenant_id, customer_id, user=user, store_id=store_id)

        message_body = (
            f"Dear {customer.name}, your account khata statement has been generated. "
            f"Current Outstanding Dues: Rs. {customer.outstanding_balance:,.2f}. "
            f"Your ledger statement is queued for delivery via {comm_type}."
        )

        communication = CustomerCommunication(
            customer_id=customer.id,
            communication_type=comm_type,
            message=message_body,
            delivery_status="PENDING" if comm_type in ("WHATSAPP", "SMS") else "SENT",
            sent_at=datetime.utcnow(),
        )
        self.db.add(communication)
        self.db.commit()
        self.db.refresh(communication)

        if comm_type == "WHATSAPP":
            try:
                from app.tasks.whatsapp_tasks import send_whatsapp_message_task
                ledger_token = create_public_document_token(
                    "customer-ledger",
                    customer.id,
                    tenant_id,
                )
                ledger_url = (
                    f"{settings.APP_BASE_URL.rstrip('/')}"
                    f"/api/v1/customers/{customer.id}/public-ledger-pdf"
                    f"?token={ledger_token}"
                )
                send_whatsapp_message_task.delay(
                    phone=customer.phone,
                    message=message_body,
                    tenant_id=tenant_id,
                    store_id=store_id,
                    communication_id=communication.id,
                    document_url=ledger_url,
                    document_filename=f"Customer_{customer.id}_Ledger.pdf",
                )
            except Exception as exc:
                communication.delivery_status = "FAILED"
                self.db.commit()
                raise AppException(
                    f"Could not queue WhatsApp ledger statement: {exc}",
                    status_code=503,
                )
        elif comm_type == "SMS":
            try:
                from app.services.sms_service import SMSService

                ledger_token = create_public_document_token(
                    "customer-ledger",
                    customer.id,
                    tenant_id,
                )
                ledger_url = (
                    f"{settings.APP_BASE_URL.rstrip('/')}"
                    f"/api/v1/customers/{customer.id}/public-ledger-pdf"
                    f"?token={ledger_token}"
                )
                SMSService(self.db).queue_custom_sms(
                    tenant_id=tenant_id,
                    phone=customer.phone,
                    message_text=f"{message_body} View PDF: {ledger_url}",
                    store_id=store_id or getattr(customer, "store_id", None),
                    customer_id=customer.id,
                    communication_id=communication.id,
                    message_type="khata_reminder",
                    raise_on_queue_error=True,
                )
            except Exception as exc:
                communication.delivery_status = "FAILED"
                self.db.commit()
                if isinstance(exc, AppException):
                    raise
                raise AppException(
                    f"Could not queue SMS ledger statement: {exc}",
                    status_code=503,
                )

        return {
            "success": True,
            "message": f"Ledger PDF statement sent successfully via {comm_type}",
            "customer_id": customer.id,
            "customer_name": customer.name,
            "phone": customer.phone,
            "outstanding_balance": customer.outstanding_balance,
            "communication_id": communication.id,
        }
