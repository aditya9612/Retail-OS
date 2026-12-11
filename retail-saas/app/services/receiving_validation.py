"""
Shared Purchase Order & GRN Receiving Validation Helper.

Provides a single canonical source of truth for:
- Row-level locking order (PurchaseOrder -> PurchaseOrderItem -> GRN -> GRNItem)
- Remaining receivable quantity calculations (using Decimal arithmetic)
- Direct PO receipt vs GRN workflow exclusivity checks
- Accepted/rejected quantity invariants
- Purchase Order status synchronization from accepted quantities
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app.core.exceptions import AppException, ConflictException, NotFoundException
from app.models.grn import GRN, GRNItem
from app.models.product import Product
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.schemas.grn import validate_grn_batch_number


@dataclass(frozen=True)
class POItemQuantityBreakdown:
    product_id: int
    ordered_quantity: Decimal
    previously_accepted_quantity: Decimal
    pending_reserved_quantity: Decimal
    direct_po_received_quantity: Decimal
    remaining_quantity: Decimal


@dataclass(frozen=True)
class ValidatedReceivingItem:
    batch_number: Optional[str]
    expiry_date: Optional[date]
    unit_cost: Decimal


def resolve_receiving_unit_cost(
    *,
    grn_item: Optional[GRNItem] = None,
    po_item: Optional[PurchaseOrderItem] = None,
    product_name: str,
) -> Decimal:
    """
    Resolve actual PO/GRN item unit cost without arbitrary fallback constants or catalog guessing.

    Raises HTTP 422 if unit_cost is missing or below the minimum inventory valuation cost (1.00).
    """
    explicit_grn_cost = None
    if grn_item is not None:
        explicit_grn_cost = getattr(grn_item, "unit_cost_col", None)
        if explicit_grn_cost is None and hasattr(grn_item, "_unit_cost"):
            explicit_grn_cost = getattr(grn_item, "_unit_cost", None)

    if explicit_grn_cost is not None:
        cost_dec = to_decimal(explicit_grn_cost)
        if cost_dec < Decimal("1.00"):
            raise AppException(
                f"Valid unit_cost (>= 1.00) is required when receiving product '{product_name}'.",
                status_code=422,
            )
        return cost_dec

    if po_item is not None and getattr(po_item, "unit_cost", None) is not None:
        po_cost_dec = to_decimal(po_item.unit_cost)
        if po_cost_dec < Decimal("1.00"):
            raise AppException(
                f"Valid unit_cost (>= 1.00) is required when receiving product '{product_name}'.",
                status_code=422,
            )
        return po_cost_dec

    raise AppException(
        f"Valid unit_cost (>= 1.00) is required when receiving product '{product_name}'.",
        status_code=422,
    )


def validate_and_resolve_receiving_item(
    *,
    product: Product,
    batch_number: Optional[str],
    expiry_date: Optional[date],
    grn_item: Optional[GRNItem] = None,
    po_item: Optional[PurchaseOrderItem] = None,
    receiving_date: Optional[date] = None,
) -> ValidatedReceivingItem:
    """
    Validate product batch/expiry tracking flags and item unit cost for both GRN and direct PO receiving.
    Ensures zero synthetic batch generation when `track_batch` is False.
    """
    unit_cost = resolve_receiving_unit_cost(
        grn_item=grn_item,
        po_item=po_item,
        product_name=product.name,
    )

    if getattr(product, "track_batch", False):
        if batch_number is None or not str(batch_number).strip():
            raise AppException(
                f"Batch number is required when receiving batch-tracked product '{product.name}'.",
                status_code=422,
            )
        try:
            resolved_batch = validate_grn_batch_number(str(batch_number))
        except ValueError as exc:
            raise AppException(str(exc), status_code=422) from exc
        if not resolved_batch:
            raise AppException(
                f"Batch number is required when receiving batch-tracked product '{product.name}'.",
                status_code=422,
            )
    else:
        resolved_batch = None

    ref_date = max(receiving_date, date.today()) if receiving_date else date.today()
    is_expiry_tracked = bool(getattr(product, "track_expiry", False))
    if is_expiry_tracked:
        if expiry_date is None:
            raise AppException(
                f"Expiry date is required when receiving expiry-tracked product '{product.name}'.",
                status_code=422,
            )
        if expiry_date <= ref_date:
            raise AppException(
                f"Product expiry date ({expiry_date}) must be after receiving date ({ref_date}) for '{product.name}'.",
                status_code=422,
            )
        resolved_expiry = expiry_date
    else:
        if expiry_date is not None and expiry_date <= ref_date:
            raise AppException(
                f"Product expiry date ({expiry_date}) must be after receiving date ({ref_date}) for '{product.name}'.",
                status_code=422,
            )
        resolved_expiry = None

    return ValidatedReceivingItem(
        batch_number=resolved_batch,
        expiry_date=resolved_expiry,
        unit_cost=unit_cost,
    )


def to_decimal(value: object) -> Decimal:
    """Safely convert numeric DB/schema values to Decimal without float artifacts."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def get_effective_grn_item_accepted_qty(item: GRNItem) -> Decimal:
    """
    Resolve effective accepted quantity for a GRNItem using Decimal arithmetic.

    Rejected quantities are never treated as accepted. If `accepted_quantity` is
    NULL (legacy pre-enhancement rows), fall back to `received_quantity - rejected_quantity`.
    """
    rec = max(Decimal("0"), to_decimal(getattr(item, "received_quantity", 0)))
    rej = max(Decimal("0"), to_decimal(getattr(item, "rejected_quantity", 0)))
    acc_raw = getattr(item, "accepted_quantity", None)
    if acc_raw is not None and not (
        to_decimal(acc_raw) == Decimal("0") and rej == Decimal("0") and rec > Decimal("0")
    ):
        return max(Decimal("0"), to_decimal(acc_raw))
    return max(Decimal("0"), rec - rej)


def get_effective_grn_item_pending_reserved_qty(item: GRNItem) -> Decimal:
    """
    Resolve quantity reserved by a pending GRN item.

    If QC has already split accepted/rejected quantities on the pending GRN,
    only the accepted portion remains reserved (the rejected portion is released
    for a replacement shipment). When accepted_quantity is None (or Swagger prefill
    accepted=0, rejected=0 with received > 0), received_quantity is reserved.
    """
    rec = max(Decimal("0"), to_decimal(getattr(item, "received_quantity", 0)))
    rej = max(Decimal("0"), to_decimal(getattr(item, "rejected_quantity", 0)))
    acc_raw = getattr(item, "accepted_quantity", None)
    if acc_raw is not None and not (
        to_decimal(acc_raw) == Decimal("0") and rej == Decimal("0") and rec > Decimal("0")
    ):
        return max(Decimal("0"), to_decimal(acc_raw))
    return max(Decimal("0"), rec - rej)


def validate_qc_quantities(
    received_quantity: object,
    accepted_quantity: object,
    rejected_quantity: object,
    *,
    item_label: Optional[str] = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """
    Enforce accepted + rejected == received with non-negative Decimal bounds.
    Raises HTTP 422 on invariant violations.
    """
    rec = to_decimal(received_quantity)
    acc = to_decimal(accepted_quantity)
    rej = to_decimal(rejected_quantity)
    prefix = f"{item_label}: " if item_label else ""

    if rec < Decimal("0") or acc < Decimal("0") or rej < Decimal("0"):
        raise AppException(
            f"{prefix}Received, accepted, and rejected quantities must be non-negative.",
            status_code=422,
        )
    if acc > rec or rej > rec or (acc + rej) != rec:
        raise AppException(
            f"{prefix}Accepted quantity plus rejected quantity must equal received quantity.",
            status_code=422,
        )
    return rec, acc, rej


class ReceivingValidationService:
    """Shared validation, locking, and PO synchronization for GRN and direct PO receiving."""

    def __init__(self, db: Session):
        self.db = db

    def lock_purchase_order_and_items(
        self,
        tenant_id: int,
        po_id: int,
    ) -> PurchaseOrder:
        """
        Acquire row locks in deterministic order:
        PurchaseOrder -> PurchaseOrderItem (id ASC).

        Issuing a no-op keyed UPDATE before SELECT ... FOR UPDATE forces SQLite's
        deferred transaction model to acquire an immediate write lock before any
        balance reads, while acting as a standard X-lock on MySQL InnoDB.
        """
        touched = (
            self.db.query(PurchaseOrder)
            .filter(
                PurchaseOrder.id == po_id,
                PurchaseOrder.tenant_id == tenant_id,
                PurchaseOrder.is_deleted == False,  # noqa: E712
            )
            .update({PurchaseOrder.id: po_id}, synchronize_session=False)
        )
        if touched == 0:
            raise NotFoundException(f"Purchase order with ID {po_id} not found")

        po = (
            self.db.query(PurchaseOrder)
            .populate_existing()
            .filter(
                PurchaseOrder.id == po_id,
                PurchaseOrder.tenant_id == tenant_id,
                PurchaseOrder.is_deleted == False,  # noqa: E712
            )
            .with_for_update()
            .first()
        )
        if not po:
            raise NotFoundException(f"Purchase order with ID {po_id} not found")

        locked_po_items = (
            self.db.query(PurchaseOrderItem)
            .populate_existing()
            .filter(PurchaseOrderItem.po_id == po.id)
            .order_by(PurchaseOrderItem.id.asc())
            .with_for_update()
            .all()
        )
        # Attach locked current-read items directly without a non-locking plain SELECT refresh
        # (prevents MySQL REPEATABLE READ snapshot regression after FOR UPDATE).
        set_committed_value(po, "items", locked_po_items)
        return po

    def lock_grn_and_linked_po(
        self,
        tenant_id: int,
        grn_id: int,
    ) -> tuple[GRN, Optional[PurchaseOrder]]:
        """
        Lock linked PurchaseOrder & PurchaseOrderItems first (if any), then lock GRN
        in deterministic order to prevent AB-BA deadlocks across concurrent workers.
        """
        po_id_row = (
            self.db.query(GRN.purchase_order_id)
            .filter(GRN.id == grn_id, GRN.tenant_id == tenant_id)
            .first()
        )
        if not po_id_row:
            raise NotFoundException("GRN not found")

        po: Optional[PurchaseOrder] = None
        if po_id_row[0] is not None:
            po = self.lock_purchase_order_and_items(tenant_id, po_id_row[0])

        grn = (
            self.db.query(GRN)
            .populate_existing()
            .filter(GRN.id == grn_id, GRN.tenant_id == tenant_id)
            .with_for_update()
            .first()
        )
        if not grn:
            raise NotFoundException("GRN not found")

        locked_grn_items = (
            self.db.query(GRNItem)
            .populate_existing()
            .filter(GRNItem.grn_id == grn.id)
            .order_by(GRNItem.id.asc())
            .with_for_update()
            .all()
        )
        set_committed_value(grn, "items", locked_grn_items)
        return grn, po

    def ensure_no_grn_for_direct_po_receive(
        self,
        tenant_id: int,
        po_id: int,
    ) -> None:
        """
        Block direct PO receiving whenever any GRN workflow (pending, received,
        or rejected) already exists for the purchase order.
        """
        existing_grn = (
            self.db.query(GRN.id, GRN.grn_number, GRN.status)
            .filter(
                GRN.tenant_id == tenant_id,
                GRN.purchase_order_id == po_id,
            )
            .order_by(GRN.id.asc())
            .with_for_update()
            .first()
        )
        if existing_grn is not None:
            raise ConflictException(
                "Direct PO receiving is not allowed while a GRN workflow exists for this purchase order."
            )

    def get_po_item_breakdown(
        self,
        tenant_id: int,
        po_item: PurchaseOrderItem,
        *,
        exclude_grn_id: Optional[int] = None,
        lock_grns: bool = False,
    ) -> POItemQuantityBreakdown:
        """
        Compute canonical remaining quantity for one PurchaseOrderItem:
        remaining = ordered - previously_accepted - pending_reserved - direct_po_received
        """
        ordered_qty = max(Decimal("0"), to_decimal(po_item.quantity))

        grn_items_q = (
            self.db.query(GRN.status, GRNItem)
            .populate_existing()
            .join(GRNItem, GRNItem.grn_id == GRN.id)
            .filter(
                GRN.tenant_id == tenant_id,
                GRN.purchase_order_id == po_item.po_id,
                GRNItem.product_id == po_item.product_id,
                GRN.status.in_(["received", "pending"]),
            )
            .order_by(GRN.id.asc(), GRNItem.id.asc())
        )
        if exclude_grn_id is not None:
            grn_items_q = grn_items_q.filter(GRN.id != exclude_grn_id)
        if lock_grns:
            grn_items_q = grn_items_q.with_for_update()

        rows = grn_items_q.all()

        previously_accepted = Decimal("0")
        pending_reserved = Decimal("0")
        for status_val, grn_item in rows:
            st = (status_val or "").strip().lower()
            if st == "received":
                previously_accepted += get_effective_grn_item_accepted_qty(grn_item)
            elif st == "pending":
                pending_reserved += get_effective_grn_item_pending_reserved_qty(grn_item)

        po_item_received = max(Decimal("0"), to_decimal(po_item.received_quantity))
        direct_po_received = max(Decimal("0"), po_item_received - previously_accepted)
        remaining = ordered_qty - previously_accepted - pending_reserved - direct_po_received

        return POItemQuantityBreakdown(
            product_id=po_item.product_id,
            ordered_quantity=ordered_qty,
            previously_accepted_quantity=previously_accepted,
            pending_reserved_quantity=pending_reserved,
            direct_po_received_quantity=direct_po_received,
            remaining_quantity=remaining,
        )

    def get_po_quantities_map(
        self,
        tenant_id: int,
        po: PurchaseOrder,
        *,
        exclude_grn_id: Optional[int] = None,
        lock_grns: bool = False,
    ) -> dict[int, POItemQuantityBreakdown]:
        """Compute quantity breakdowns keyed by product_id for every item in a PO."""
        return {
            po_item.product_id: self.get_po_item_breakdown(
                tenant_id,
                po_item,
                exclude_grn_id=exclude_grn_id,
                lock_grns=lock_grns,
            )
            for po_item in (po.items or [])
        }

    def validate_requested_quantity(
        self,
        breakdown: POItemQuantityBreakdown,
        requested_quantity: object,
        *,
        context_label: str = "Product",
    ) -> Decimal:
        """
        Ensure requested receivable quantity is > 0 and <= remaining_quantity.
        Raises HTTP 409 on over-receiving.
        """
        req = to_decimal(requested_quantity)
        if req <= Decimal("0"):
            raise AppException(
                f"{context_label} #{breakdown.product_id}: Quantity must be greater than zero.",
                status_code=422,
            )
        if req > max(Decimal("0"), breakdown.remaining_quantity):
            avail = max(Decimal("0"), breakdown.remaining_quantity)
            raise ConflictException(
                f"Received quantity exceeds the remaining purchase order quantity. "
                f"({context_label} #{breakdown.product_id}: requested {req}, remaining {avail})"
            )
        return req

    @staticmethod
    def compute_po_status(po: PurchaseOrder) -> str:
        """
        Calculate PurchaseOrder status strictly from accepted/received quantities.
        Never overwrites 'cancelled'. Preserves 'draft' if zero quantity is accepted.
        """
        current = (po.status or "draft").strip().lower()
        if current == "cancelled":
            return "cancelled"

        total_ordered = sum((max(Decimal("0"), to_decimal(it.quantity)) for it in (po.items or [])), Decimal("0"))
        total_received = sum(
            (max(Decimal("0"), to_decimal(it.received_quantity)) for it in (po.items or [])),
            Decimal("0"),
        )

        if total_ordered > Decimal("0") and total_received >= total_ordered:
            return "received"
        if total_received > Decimal("0"):
            return "partially_received"
        if current == "draft":
            return "draft"
        return "approved"
