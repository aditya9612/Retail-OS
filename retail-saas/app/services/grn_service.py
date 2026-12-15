import csv
from datetime import date, datetime
from decimal import Decimal
import io
import secrets
from typing import Optional

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from sqlalchemy.orm import Session

from app.core.exceptions import AppException, BadRequestException, ConflictException, NotFoundException
from app.core.security import enforce_single_store_access, resolve_authorized_store_id, resolve_effective_store_id

from app.models.grn import GRN, GRNItem
from app.models.product import Product
from app.models.purchase_order import PurchaseOrder
from app.models.store import Store
from app.models.warehouse import Warehouse
from app.repositories.grn_repo import GRNRepository
from app.schemas.grn import GRNCreate, GRNQualityCheckRequest, GRNUpdate
from app.schemas.inventory import StockInRequest
from app.services.inventory_service import InventoryService
from app.services.receiving_validation import (
    ReceivingValidationService,
    get_effective_grn_item_accepted_qty,
    to_decimal,
    validate_and_resolve_receiving_item,
    validate_qc_quantities,
)
from app.utils.constants import StockMovementType
from app.utils.validators import validate_quantity_for_uom


class GRNNumberedCanvas(canvas.Canvas):
    """
    Two-pass ReportLab canvas that dynamically counts total pages
    and renders a standardized, professional fixed footer across every page.
    """
    def __init__(self, *args, **kwargs):
        kwargs["pageCompression"] = 0
        super().__init__(*args, **kwargs)
        self._saved_page_states = []
        self.footer_left = "This is a computer-generated Goods Receipt Note (GRN) | Retail-OS Inward Logistics"
        self.printed_at = ""

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_page_footer(num_pages)
            super().showPage()
        super().save()

    def _draw_page_footer(self, page_count: int):
        self.saveState()
        margin_left = 15 * mm
        margin_right = A4[0] - 15 * mm

        # Bottom divider rule above footer
        self.setStrokeColorRGB(0.8, 0.84, 0.88)
        self.setLineWidth(0.6)
        self.line(margin_left, 14 * mm, margin_right, 14 * mm)

        # Footer text
        self.setFont("Helvetica", 7.5)
        self.setFillColorRGB(0.4, 0.45, 0.55)
        self.drawString(margin_left, 9 * mm, self.footer_left)
        page_info = f"Page {self._pageNumber} of {page_count}"
        if self.printed_at:
            page_info += f" | Printed: {self.printed_at}"
        self.drawRightString(margin_right, 9 * mm, page_info)
        self.restoreState()


class GRNService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = GRNRepository(db)

    def _resolve_target_store_id(
        self,
        tenant_id: int,
        grn: GRN,
    ) -> int:
        """
        Determines the target store_id for stock-in.
        Priority:
        1. Explicit store_id on GRN (Direct Store Delivery).
        2. Warehouse's store_id (auto-provisions backing store if standalone warehouse).
        3. Purchase Order's store_id.
        4. Main active store of the tenant.
        """
        # 1. From explicit GRN store_id
        if grn.store_id:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == grn.store_id,
                    Store.tenant_id == tenant_id,
                )
                .first()
            )
            if store:
                return store.id

        # 2. From warehouse
        if grn.warehouse_id:
            warehouse = (
                self.db.query(Warehouse)
                .filter(
                    Warehouse.id == grn.warehouse_id,
                    Warehouse.tenant_id == tenant_id,
                )
                .first()
            )
            if not warehouse:
                raise NotFoundException("Warehouse not found")

            if warehouse.store_id:
                return warehouse.store_id

            # Standalone warehouse without linked store: auto-provision a backing storage location
            suffix = secrets.token_hex(2).upper()
            store = Store(
                tenant_id=tenant_id,
                name=f"{warehouse.name} Storage",
                code=warehouse.code or f"WH-{warehouse.id}-{suffix}",
                address=warehouse.address,
                is_active=True,
                is_main=False,
            )
            self.db.add(store)
            self.db.flush()
            warehouse.store_id = store.id
            self.db.flush()
            return store.id

        # 3. From Purchase Order
        if grn.purchase_order_id:
            po = (
                self.db.query(PurchaseOrder)
                .filter(
                    PurchaseOrder.id == grn.purchase_order_id,
                    PurchaseOrder.tenant_id == tenant_id,
                )
                .first()
            )
            if po and po.store_id:
                return po.store_id

        # 4. From Tenant Main Store
        main_store = (
            self.db.query(Store)
            .filter(
                Store.tenant_id == tenant_id,
                Store.is_active == True,
            )
            .order_by(Store.is_main.desc(), Store.id.asc())
            .first()
        )
        if main_store:
            return main_store.id

        raise AppException("No active store or warehouse found for inventory receiving")

    def create(
        self,
        tenant_id: int,
        data: GRNCreate,
        user_id: Optional[int] = None,
        user=None,
    ) -> GRN:
        # 1. Validate Warehouse if specified
        warehouse = None
        if data.warehouse_id is not None:
            warehouse = (
                self.db.query(Warehouse)
                .filter(
                    Warehouse.id == data.warehouse_id,
                    Warehouse.tenant_id == tenant_id,
                )
                .first()
            )
            if not warehouse:
                raise NotFoundException(
                    f"Warehouse with ID {data.warehouse_id} not found"
                )

        # 2. Validate Store if specified (Direct Store Delivery)
        if data.store_id is not None:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == data.store_id,
                    Store.tenant_id == tenant_id,
                    Store.is_active.is_(True),
                )
                .first()
            )
            if not store:
                raise NotFoundException("Store not found")

        # 3. Validate PO if specified (locked cleanly to prevent concurrent over-reservation)
        po = None
        validator = ReceivingValidationService(self.db)
        breakdown_map = {}
        if data.purchase_order_id is not None:
            po = validator.lock_purchase_order_and_items(tenant_id, data.purchase_order_id)

            po_status = (po.status or "").strip().lower()
            if po_status == "cancelled":
                raise ConflictException(
                    f"Cannot create GRN for cancelled Purchase Order #{po.order_number}"
                )
            if po_status == "received":
                raise ConflictException(
                    f"Purchase Order #{po.order_number} has already been fully received. Cannot create another GRN."
                )

            breakdown_map = validator.get_po_quantities_map(
                tenant_id,
                po,
                lock_grns=True,
            )

            if data.items:
                po_items_map = {item.product_id: item for item in po.items}
                for item in data.items:
                    if item.product_id not in po_items_map:
                        raise AppException(
                            f"Product ID {item.product_id} does not exist in Purchase Order {po.order_number or po.id}"
                        )
                    po_item = po_items_map[item.product_id]
                    if item.ordered_quantity and item.ordered_quantity > po_item.quantity:
                        raise AppException(
                            f"Ordered quantity ({item.ordered_quantity}) for product ID {item.product_id} cannot exceed Purchase Order quantity ({po_item.quantity})"
                        )
                    rej_qty = to_decimal(item.rejected_quantity or 0)
                    if item.accepted_quantity is not None and not (
                        item.accepted_quantity == 0 and rej_qty == Decimal("0") and item.received_quantity > 0
                    ):
                        _, acc_qty, _ = validate_qc_quantities(
                            item.received_quantity,
                            item.accepted_quantity,
                            rej_qty,
                            item_label=f"Product #{item.product_id}",
                        )
                    else:
                        if rej_qty > to_decimal(item.received_quantity):
                            raise AppException(
                                "Accepted quantity plus rejected quantity must equal received quantity.",
                                status_code=422,
                            )
                        acc_qty = max(Decimal("0"), to_decimal(item.received_quantity) - rej_qty)

                    if to_decimal(item.received_quantity) <= Decimal("0"):
                        raise AppException(
                            f"Product #{item.product_id}: Received quantity must be greater than zero.",
                            status_code=422,
                        )

                    # Validate against remaining receivable balance (including pending reservations)
                    req_to_reserve = acc_qty if acc_qty > Decimal("0") else to_decimal(item.received_quantity)
                    validator.validate_requested_quantity(
                        breakdown_map[item.product_id],
                        req_to_reserve,
                    )
        else:
            if data.items:
                for item in data.items:
                    product = (
                        self.db.query(Product)
                        .filter(
                            Product.id == item.product_id,
                            Product.tenant_id == tenant_id,
                        )
                        .first()
                    )
                    if not product:
                        raise NotFoundException(
                            f"Product with ID {item.product_id} not found"
                        )

        if user is not None:
            wh_store_id = warehouse.store_id if warehouse else None
            po_store_id = po.store_id if po else None
            if data.store_id is not None and wh_store_id is not None and data.store_id != wh_store_id:
                raise ConflictException("Selected store_id does not match warehouse's assigned store")
            if data.store_id is not None and po_store_id is not None and data.store_id != po_store_id:
                raise ConflictException("Selected store_id does not match purchase order's store")
            candidate_store = (
                data.store_id
                if data.store_id is not None
                else (wh_store_id or po_store_id)
            )
            effective_store = resolve_authorized_store_id(
                self.db,
                user,
                candidate_store,
                allow_tenant_default=False,
                require_active=False,
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create GRN for another store",
                not_found_msg="Store not found",
            )
            if data.store_id is None and effective_store is not None:
                data.store_id = effective_store

        # 4. Prevent duplicate Supplier Invoice / Delivery Challan
        if data.invoice_number and data.invoice_number.strip():
            cleaned_invoice = data.invoice_number.strip()
            existing_invoice_grn = (
                self.db.query(GRN)
                .filter(
                    GRN.tenant_id == tenant_id,
                    GRN.invoice_number == cleaned_invoice,
                    GRN.status.in_(["pending", "received"]),
                )
                .first()
            )
            if existing_invoice_grn:
                raise ConflictException(
                    f"A GRN with invoice number '{cleaned_invoice}' already exists ({existing_invoice_grn.grn_number}) with status '{existing_invoice_grn.status}'. Duplicate inwarding is not allowed."
                )

        # 5. Prevent duplicate identical pending GRNs (anti-double click protection)
        if not data.invoice_number and not data.purchase_order_id and data.items:
            recent_pending = (
                self.db.query(GRN)
                .filter(
                    GRN.tenant_id == tenant_id,
                    GRN.warehouse_id == data.warehouse_id,
                    GRN.store_id == data.store_id,
                    GRN.status == "pending",
                )
                .order_by(GRN.created_at.desc())
                .first()
            )
            if recent_pending and recent_pending.items:
                recent_items = {(it.product_id, it.received_quantity) for it in recent_pending.items}
                incoming_items = {(it.product_id, it.received_quantity) for it in data.items}
                if recent_items == incoming_items:
                    raise ConflictException(
                        f"An identical pending GRN ({recent_pending.grn_number}) already exists for this destination. Please receive or discard it to avoid duplicate stock inwarding."
                    )

        # 6. Validate items list (no duplicate product lines in single request)
        if data.items:
            seen_products = set()
            for it in data.items:
                if it.product_id in seen_products:
                    raise ConflictException(f"Duplicate product #{it.product_id} found in item list. Please combine quantities into a single row.")
                seen_products.add(it.product_id)

        # 7. Generate unique GRN number
        import uuid
        unique_suffix = uuid.uuid4().hex[:6].upper()
        timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
        grn_number = f"GRN-{timestamp}-{unique_suffix}"

        # 8. Always initialize GRNs in pending state (never bypass QC/receive via remarks)
        status = "pending"
        received_at = None

        grn = GRN(
            tenant_id=tenant_id,
            purchase_order_id=data.purchase_order_id,
            warehouse_id=data.warehouse_id,
            store_id=data.store_id,
            grn_number=grn_number,
            status=status,
            invoice_number=data.invoice_number,
            invoice_date=data.invoice_date,
            vehicle_number=data.vehicle_number,
            transporter_name=data.transporter_name,
            remarks=data.remarks,
            created_by_id=user_id,
            received_at=received_at,
        )

        # 5. Handle items
        if data.items:
            for item in data.items:
                product = (
                    self.db.query(Product)
                    .filter(
                        Product.id == item.product_id,
                        Product.tenant_id == tenant_id,
                    )
                    .first()
                )
                if not product:
                    raise NotFoundException(f"Product #{item.product_id} not found")

                ordered_qty = item.ordered_quantity if item.ordered_quantity is not None else item.received_quantity
                rejected_qty = item.rejected_quantity if item.rejected_quantity is not None else Decimal("0")
                if item.accepted_quantity is not None and not (item.accepted_quantity == 0 and rejected_qty == 0 and item.received_quantity > 0):
                    accepted_qty = item.accepted_quantity
                else:
                    accepted_qty = max(Decimal("0"), Decimal(str(item.received_quantity)) - Decimal(str(rejected_qty)))

                prod_unit = getattr(product, "unit", "pcs")
                try:
                    ordered_qty = validate_quantity_for_uom(ordered_qty, unit=prod_unit, field_name="Ordered quantity", allow_zero=False, max_decimal_places=3, max_value=Decimal("100000"))
                    item.received_quantity = validate_quantity_for_uom(item.received_quantity, unit=prod_unit, field_name="Received quantity", allow_zero=True, max_decimal_places=3, max_value=Decimal("100000"))
                    accepted_qty = validate_quantity_for_uom(accepted_qty, unit=prod_unit, field_name="Accepted quantity", allow_zero=True, max_decimal_places=3, max_value=Decimal("100000"))
                    rejected_qty = validate_quantity_for_uom(rejected_qty, unit=prod_unit, field_name="Rejected quantity", allow_zero=True, max_decimal_places=3, max_value=Decimal("100000"))
                except ValueError as exc:
                    raise AppException(str(exc), status_code=422) from exc

                # Resolve unit cost from request or linked PO only (never fabricate from product catalog)
                cost = None
                if item.unit_cost is not None:
                    item_cost_dec = to_decimal(item.unit_cost)
                    if Decimal("0") < item_cost_dec < Decimal("1.00"):
                        raise AppException(
                            f"Product #{item.product_id}: Valid unit_cost (>= 1.00) is required.",
                            status_code=422,
                        )
                    if item_cost_dec >= Decimal("1.00"):
                        cost = item_cost_dec
                if cost is None and po and po.items:
                    po_match = next((pi for pi in po.items if pi.product_id == item.product_id), None)
                    if po_match and po_match.unit_cost is not None and to_decimal(po_match.unit_cost) > Decimal("0"):
                        cost = to_decimal(po_match.unit_cost)
                if cost is None and item.unit_cost is not None:
                    cost = to_decimal(item.unit_cost)

                grn_item = GRNItem(
                    product_id=item.product_id,
                    ordered_quantity=ordered_qty,
                    received_quantity=item.received_quantity,
                    accepted_quantity=accepted_qty,
                    rejected_quantity=rejected_qty,
                    damage_reason=item.damage_reason,
                    batch_number=item.batch_number,
                    expiry_date=item.expiry_date,
                    remarks=item.remarks,
                )
                if cost is not None:
                    grn_item.unit_cost = cost
                grn.items.append(grn_item)

        elif po and po.items:
            # Auto-populate items from purchase order where remaining receivable balance > 0
            for po_item in po.items:
                breakdown = breakdown_map.get(po_item.product_id)
                remaining = breakdown.remaining_quantity if breakdown else Decimal("0")
                if remaining > Decimal("0"):
                    grn_item = GRNItem(
                        product_id=po_item.product_id,
                        ordered_quantity=po_item.quantity,
                        received_quantity=remaining,
                        accepted_quantity=remaining,
                        rejected_quantity=Decimal("0"),
                        remarks=f"Auto-generated from PO #{po.order_number}",
                    )
                    grn_item.unit_cost = po_item.unit_cost
                    grn.items.append(grn_item)

            if not grn.items:
                raise ConflictException(
                    "Received quantity exceeds the remaining purchase order quantity. No receivable balance remains."
                )

        if not grn.items:
            raise AppException("GRN must contain at least one item")

        try:
            return self.repo.create(grn)
        except Exception:
            self.db.rollback()
            raise

    def list(
        self,
        tenant_id: int,
        purchase_order_id: Optional[int] = None,
        warehouse_id: Optional[int] = None,
        store_id: Optional[int] = None,
        supplier_id: Optional[int] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        skip: Optional[int] = None,
        limit: Optional[int] = None,
        user=None,
    ) -> list[GRN]:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view GRNs for another store",
            )
        return self.repo.list(
            tenant_id=tenant_id,
            purchase_order_id=purchase_order_id,
            warehouse_id=warehouse_id,
            store_id=store_id,
            supplier_id=supplier_id,
            status=status,
            search=search,
            from_date=from_date,
            to_date=to_date,
            page=page,
            page_size=page_size,
            skip=skip,
            limit=limit,
        )

    def list_with_counts(
        self,
        tenant_id: int,
        purchase_order_id: Optional[int] = None,
        warehouse_id: Optional[int] = None,
        store_id: Optional[int] = None,
        supplier_id: Optional[int] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        skip: Optional[int] = None,
        limit: Optional[int] = None,
        user=None,
    ) -> dict:
        from app.utils.pagination import compute_total_pages
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view GRNs for another store",
            )
        items = self.list(
            tenant_id=tenant_id,
            purchase_order_id=purchase_order_id,
            warehouse_id=warehouse_id,
            store_id=store_id,
            supplier_id=supplier_id,
            status=status,
            search=search,
            from_date=from_date,
            to_date=to_date,
            page=page,
            page_size=page_size,
            skip=skip,
            limit=limit,
        )
        all_filtered = self.list(
            tenant_id=tenant_id,
            purchase_order_id=purchase_order_id,
            warehouse_id=warehouse_id,
            store_id=store_id,
            supplier_id=supplier_id,
            status=status,
            search=search,
            from_date=from_date,
            to_date=to_date,
        )
        total = len(all_filtered)
        eff_page = page if page is not None else 1
        eff_size = page_size if page_size is not None else (limit if limit is not None else total)
        total_pages = compute_total_pages(total, eff_size) if eff_size else (1 if total > 0 else 0)
        counts = self.repo.get_counts(tenant_id=tenant_id, store_id=store_id)
        return {
            "success": True,
            "message": "GRNs retrieved successfully" if items else "No GRNs found",
            "items": items,
            "total": total,
            "page": eff_page,
            "page_size": eff_size,
            "total_pages": total_pages,
            "counts": counts,
        }

    def get(
        self,
        tenant_id: int,
        grn_id: int,
        user=None,
    ) -> GRN:
        grn = self.repo.get_by_id(
            grn_id=grn_id,
            tenant_id=tenant_id,
        )
        if not grn:
            raise NotFoundException("GRN not found")
        if user is not None:
            grn_store_id = (
                grn.store_id
                or (grn.warehouse.store_id if getattr(grn, "warehouse", None) else None)
                or (grn.purchase_order.store_id if getattr(grn, "purchase_order", None) else None)
            )
            enforce_single_store_access(
                self.db,
                user,
                grn_store_id,
                cross_store_msg="Access denied: GRN belongs to another store",
                not_found_msg="GRN not found",
            )
        return grn

    def get_by_number(
        self,
        tenant_id: int,
        grn_number: str,
        user=None,
    ) -> GRN:
        grn = self.repo.get_by_number(
            grn_number=grn_number,
            tenant_id=tenant_id,
        )
        if not grn:
            raise NotFoundException(f"GRN with number '{grn_number}' not found")
        if user is not None:
            grn_store_id = (
                grn.store_id
                or (grn.warehouse.store_id if getattr(grn, "warehouse", None) else None)
                or (grn.purchase_order.store_id if getattr(grn, "purchase_order", None) else None)
            )
            enforce_single_store_access(
                self.db,
                user,
                grn_store_id,
                cross_store_msg="Access denied: GRN belongs to another store",
                not_found_msg=f"GRN with number '{grn_number}' not found",
            )
        return grn

    def stats(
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
                cross_store_msg="Access denied: cannot view GRN stats for another store",
                not_found_msg="Store not found",
            )
        if store_id is not None:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == store_id,
                    Store.tenant_id == tenant_id,
                )
                .first()
            )
            if not store:
                raise NotFoundException("Store not found")
        return self.repo.get_stats(tenant_id, store_id=store_id)

    def receive(
        self,
        tenant_id: int,
        grn_id: int,
        user_id: Optional[int] = None,
        user=None,
    ) -> GRN:
        # 0. Authorization & existence pre-check
        self.get(
            tenant_id=tenant_id,
            grn_id=grn_id,
            user=user,
        )

        validator = ReceivingValidationService(self.db)
        try:
            # 1. Acquire deterministic row locks: PO -> POItems -> GRN -> GRNItems
            grn, po = validator.lock_grn_and_linked_po(tenant_id, grn_id)

            if grn.status == "received":
                raise ConflictException("GRN has already been received.")

            if grn.status == "rejected":
                raise ConflictException("Cannot receive a rejected GRN")

            # Atomically claim the pending GRN row (CAS guard even if dialect ignores FOR UPDATE)
            claimed_at = datetime.utcnow()
            claim_values = {
                GRN.status: "received",
                GRN.received_at: claimed_at,
            }
            if user_id:
                claim_values[GRN.received_by_id] = user_id

            claimed = (
                self.db.query(GRN)
                .filter(
                    GRN.id == grn_id,
                    GRN.tenant_id == tenant_id,
                    GRN.status == "pending",
                )
                .update(claim_values, synchronize_session=False)
            )
            if claimed == 0:
                raise ConflictException("GRN has already been received.")

            grn.status = "received"
            grn.received_at = claimed_at
            if user_id:
                grn.received_by_id = user_id

            if po is not None:
                po_status = (po.status or "").strip().lower()
                if po_status == "cancelled":
                    raise ConflictException(
                        f"Cannot receive GRN for cancelled purchase order '{po.order_number}'"
                    )

            # 2. Revalidate cumulative remaining PO quantities and accepted/rejected invariants before any stock write
            breakdown_map = {}
            po_items_by_product = {}
            if po is not None:
                breakdown_map = validator.get_po_quantities_map(
                    tenant_id,
                    po,
                    exclude_grn_id=grn.id,
                    lock_grns=True,
                )
                po_items_by_product = {pi.product_id: pi for pi in (po.items or [])}

            validated_inwards: list[tuple] = []
            total_accepted_inward = Decimal("0")

            for item in grn.items:
                if item.accepted_quantity is not None and item.rejected_quantity is not None:
                    validate_qc_quantities(
                        item.received_quantity,
                        item.accepted_quantity,
                        item.rejected_quantity,
                        item_label=f"GRN Item #{item.id}",
                    )
                qty_to_inward = get_effective_grn_item_accepted_qty(item)
                if qty_to_inward <= Decimal("0"):
                    continue

                if po is not None:
                    if item.product_id not in breakdown_map:
                        raise NotFoundException(
                            f"Product #{item.product_id} is not part of purchase order '{po.order_number}'"
                        )
                    validator.validate_requested_quantity(
                        breakdown_map[item.product_id],
                        qty_to_inward,
                    )

                product = (
                    self.db.query(Product)
                    .filter(
                        Product.id == item.product_id,
                        Product.tenant_id == tenant_id,
                    )
                    .first()
                )
                if not product:
                    raise NotFoundException(f"Product #{item.product_id} not found")

                po_item = po_items_by_product.get(item.product_id)
                validated_item = validate_and_resolve_receiving_item(
                    product=product,
                    batch_number=item.batch_number,
                    expiry_date=item.expiry_date,
                    grn_item=item,
                    po_item=po_item,
                )

                total_accepted_inward += qty_to_inward
                validated_inwards.append((item, qty_to_inward, validated_item, po_item))

            if total_accepted_inward <= Decimal("0"):
                raise ConflictException(
                    "Cannot receive GRN with zero accepted quantity; reject the GRN instead."
                )

            # 3. Resolve destination store
            target_store_id = self._resolve_target_store_id(tenant_id, grn)
            supplier_id = po.supplier_id if po else None
            inventory_service = InventoryService(self.db)

            # 4. Process stock-in for every validated accepted item
            for item, qty_to_inward, validated_item, po_item in validated_inwards:
                prod_obj = item.product or (
                    self.db.query(Product)
                    .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                    .first()
                )
                try:
                    qty_to_inward = validate_quantity_for_uom(
                        qty_to_inward,
                        unit=getattr(prod_obj, "unit", "pcs") if prod_obj else "pcs",
                        field_name=f"Accepted quantity (product {item.product_id})",
                        allow_zero=False,
                        max_decimal_places=3,
                        max_value=Decimal("100000"),
                    )
                except ValueError as exc:
                    raise AppException(str(exc), status_code=422) from exc

                stock_in_kwargs = {
                    "store_id": target_store_id,
                    "product_id": item.product_id,
                    "quantity": qty_to_inward,
                    "supplier_id": supplier_id,
                    "unit_cost": validated_item.unit_cost,
                    "notes": f"GRN Inward: {grn.grn_number}" + (f" (PO: {po.order_number})" if po else ""),
                }
                if validated_item.batch_number is not None:
                    stock_in_kwargs["batch_number"] = validated_item.batch_number
                if validated_item.expiry_date is not None:
                    stock_in_kwargs["expiry_date"] = validated_item.expiry_date

                stock_in_req = StockInRequest(**stock_in_kwargs)

                inventory_service.stock_in(
                    tenant_id=tenant_id,
                    data=stock_in_req,
                    commit=False,
                    movement_type=StockMovementType.STOCK_IN.value,
                    reference_id=grn.id,
                    reference_type=grn.grn_number,
                    created_by=user_id or (getattr(user, "id", None) if user else None),
                )

                if po_item is not None:
                    updated_po_rec = to_decimal(po_item.received_quantity) + qty_to_inward
                    po_item.received_quantity = updated_po_rec

            # 5. If linked to PO, sync PO status strictly from accepted/received quantities
            if po is not None and po.items:
                po.status = ReceivingValidationService.compute_po_status(po)
                self.db.add(po)

            # 6. Finalize GRN state only after all items succeed
            grn.status = "received"
            grn.received_at = datetime.utcnow()
            if user_id:
                grn.received_by_id = user_id

            self.db.commit()
            self.db.refresh(grn)
            return grn
        except Exception:
            self.db.rollback()
            raise

    def reject(
        self,
        tenant_id: int,
        grn_id: int,
        reason: Optional[str] = None,
        user_id: Optional[int] = None,
        user=None,
    ) -> GRN:
        self.get(
            tenant_id=tenant_id,
            grn_id=grn_id,
            user=user,
        )

        validator = ReceivingValidationService(self.db)
        try:
            grn, _po = validator.lock_grn_and_linked_po(tenant_id, grn_id)

            if grn.status == "received":
                raise ConflictException("Cannot reject a GRN that has already been received into inventory")
            if grn.status == "rejected":
                raise ConflictException("GRN has already been rejected")

            grn.status = "rejected"
            if reason:
                grn.rejection_reason = reason
            if user_id:
                grn.received_by_id = user_id

            for item in grn.items:
                item.rejected_quantity = item.received_quantity
                item.accepted_quantity = 0
                if reason:
                    item.damage_reason = reason

            return self.repo.update(grn)
        except Exception:
            self.db.rollback()
            raise

    def quality_check(
        self,
        tenant_id: int,
        grn_id: int,
        data: GRNQualityCheckRequest,
        user=None,
    ) -> GRN:
        self.get(
            tenant_id=tenant_id,
            grn_id=grn_id,
            user=user,
        )

        validator = ReceivingValidationService(self.db)
        try:
            grn, po = validator.lock_grn_and_linked_po(tenant_id, grn_id)

            if grn.status != "pending":
                raise ConflictException("Quality inspection can only be performed on pending GRNs")

            breakdown_map = {}
            if po is not None:
                breakdown_map = validator.get_po_quantities_map(
                    tenant_id,
                    po,
                    exclude_grn_id=grn.id,
                    lock_grns=True,
                )

            item_map = {item.id: item for item in grn.items}
            product_map = {item.product_id: item for item in grn.items}
            for qc_item in data.items:
                target_id = getattr(qc_item, "grn_item_id", None) or getattr(qc_item, "item_id", None) or getattr(qc_item, "id", None)
                if target_id in item_map:
                    item = item_map[target_id]
                elif target_id in product_map:
                    item = product_map[target_id]
                else:
                    raise NotFoundException(f"Item #{target_id} does not belong to this GRN")

                if item.received_quantity > 0 and (qc_item.accepted_quantity + qc_item.rejected_quantity) == 0:
                    raise AppException(
                        f"Item #{item.id}: Received quantity ({item.received_quantity}) cannot be left without acceptance or rejection",
                        status_code=422,
                    )

                validate_qc_quantities(
                    item.received_quantity,
                    qc_item.accepted_quantity,
                    qc_item.rejected_quantity,
                    item_label=f"Item #{item.id}",
                )

                if qc_item.rejected_quantity > 0 and (not qc_item.damage_reason or not qc_item.damage_reason.strip()):
                    raise AppException(
                        f"Item #{item.id}: Damage reason is required when rejected quantity is greater than 0",
                        status_code=422,
                    )

                if po is not None and qc_item.accepted_quantity > 0 and item.product_id in breakdown_map:
                    validator.validate_requested_quantity(
                        breakdown_map[item.product_id],
                        qc_item.accepted_quantity,
                    )

                qc_prod = item.product or (
                    self.db.query(Product)
                    .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                    .first()
                )
                qc_unit = getattr(qc_prod, "unit", "pcs") if qc_prod else "pcs"
                try:
                    qc_item.accepted_quantity = validate_quantity_for_uom(qc_item.accepted_quantity, unit=qc_unit, field_name="Accepted quantity", allow_zero=True, max_decimal_places=3, max_value=Decimal("100000"))
                    qc_item.rejected_quantity = validate_quantity_for_uom(qc_item.rejected_quantity, unit=qc_unit, field_name="Rejected quantity", allow_zero=True, max_decimal_places=3, max_value=Decimal("100000"))
                except ValueError as exc:
                    raise AppException(str(exc), status_code=422) from exc

                item.accepted_quantity = qc_item.accepted_quantity
                item.rejected_quantity = qc_item.rejected_quantity
                if qc_item.damage_reason:
                    item.damage_reason = qc_item.damage_reason
                elif qc_item.rejected_quantity == 0:
                    item.damage_reason = None
                if qc_item.batch_number:
                    item.batch_number = qc_item.batch_number
                if qc_item.expiry_date:
                    receiving_date = (
                        grn.received_at.date()
                        if grn.received_at
                        else (grn.invoice_date if grn.invoice_date else (grn.created_at.date() if grn.created_at else date.today()))
                    )
                    ref_date = max(receiving_date, date.today())
                    if qc_item.expiry_date <= ref_date:
                        raise BadRequestException(
                            f"Product expiry date ({qc_item.expiry_date}) cannot be equal to or earlier than receiving date ({ref_date})"
                        )
                    item.expiry_date = qc_item.expiry_date
                if qc_item.remarks:
                    item.remarks = qc_item.remarks

            return self.repo.update(grn)
        except Exception:
            self.db.rollback()
            raise

    def update(
        self,
        tenant_id: int,
        grn_id: int,
        data: GRNUpdate,
        user_id: Optional[int] = None,
        user=None,
    ) -> GRN:
        self.get(
            tenant_id=tenant_id,
            grn_id=grn_id,
            user=user,
        )

        validator = ReceivingValidationService(self.db)
        try:
            grn, po = validator.lock_grn_and_linked_po(tenant_id, grn_id)

            if grn.status in ("received", "rejected"):
                raise ConflictException(f"Cannot update a GRN that has already been {grn.status}")

            if data.warehouse_id is not None:
                warehouse = (
                    self.db.query(Warehouse)
                    .filter(Warehouse.id == data.warehouse_id, Warehouse.tenant_id == tenant_id)
                    .first()
                )
                if not warehouse:
                    raise NotFoundException(f"Warehouse #{data.warehouse_id} not found")
                if user is not None and warehouse.store_id is not None:
                    resolve_authorized_store_id(
                        self.db,
                        user,
                        warehouse.store_id,
                        allow_tenant_default=False,
                        require_active=False,
                        missing_store_msg="Access denied: user has no assigned store",
                        cross_store_msg="Access denied: cannot move GRN to another store",
                        not_found_msg="Store not found",
                    )
                grn.warehouse_id = data.warehouse_id
                if data.store_id is None and warehouse.store_id is not None:
                    grn.store_id = warehouse.store_id

            if data.store_id is not None:
                if user is not None:
                    resolve_authorized_store_id(
                        self.db,
                        user,
                        data.store_id,
                        allow_tenant_default=False,
                        require_active=False,
                        missing_store_msg="Access denied: user has no assigned store",
                        cross_store_msg="Access denied: cannot move GRN to another store",
                        not_found_msg="Store not found",
                    )
                store = (
                    self.db.query(Store)
                    .filter(Store.id == data.store_id, Store.tenant_id == tenant_id)
                    .first()
                )
                if not store:
                    raise NotFoundException(f"Store #{data.store_id} not found")
                grn.store_id = data.store_id

            if data.invoice_number is not None:
                existing_inv = (
                    self.db.query(GRN)
                    .filter(
                        GRN.tenant_id == tenant_id,
                        GRN.invoice_number == data.invoice_number,
                        GRN.id != grn_id,
                    )
                    .first()
                )
                if existing_inv:
                    raise ConflictException(f"Invoice number '{data.invoice_number}' is already used by another GRN ({existing_inv.grn_number})")
                grn.invoice_number = data.invoice_number

            if data.invoice_date is not None:
                grn.invoice_date = data.invoice_date

            if data.vehicle_number is not None:
                grn.vehicle_number = data.vehicle_number

            if data.transporter_name is not None:
                grn.transporter_name = data.transporter_name

            if data.remarks is not None:
                grn.remarks = data.remarks

            if data.items:
                breakdown_map = {}
                if po is not None:
                    breakdown_map = validator.get_po_quantities_map(
                        tenant_id,
                        po,
                        exclude_grn_id=grn.id,
                        lock_grns=True,
                    )

                item_map = {item.id: item for item in grn.items}
                for item_data in data.items:
                    if item_data.id not in item_map:
                        raise NotFoundException(f"Item #{item_data.id} does not belong to this GRN")

                    item = item_map[item_data.id]

                    if item_data.received_quantity is not None:
                        if item.ordered_quantity and item.ordered_quantity > 0 and item_data.received_quantity > item.ordered_quantity:
                            raise BadRequestException(
                                f"Item #{item.id}: Received quantity ({item_data.received_quantity}) cannot be greater than ordered quantity ({item.ordered_quantity})"
                            )
                        item.received_quantity = item_data.received_quantity

                    if item_data.rejected_quantity is not None:
                        rec_qty = item.received_quantity
                        if item_data.rejected_quantity > rec_qty:
                            raise AppException(
                                f"Item #{item.id}: Accepted quantity plus rejected quantity must equal received quantity.",
                                status_code=422,
                            )
                        item.rejected_quantity = item_data.rejected_quantity
                        if item_data.damage_reason is not None:
                            item.damage_reason = item_data.damage_reason
                        elif item_data.rejected_quantity == 0:
                            item.damage_reason = None

                    if item_data.accepted_quantity is not None:
                        item.accepted_quantity = item_data.accepted_quantity
                    elif item_data.rejected_quantity is not None or item_data.received_quantity is not None:
                        rej = item.rejected_quantity or 0
                        rec = item.received_quantity or 0
                        item.accepted_quantity = max(0, rec - rej)

                    validate_qc_quantities(
                        item.received_quantity,
                        item.accepted_quantity if item.accepted_quantity is not None else max(0, item.received_quantity - (item.rejected_quantity or 0)),
                        item.rejected_quantity or 0,
                        item_label=f"Item #{item.id}",
                    )

                    if po is not None and item.product_id in breakdown_map:
                        eff_acc = get_effective_grn_item_accepted_qty(item)
                        if eff_acc > Decimal("0"):
                            validator.validate_requested_quantity(
                                breakdown_map[item.product_id],
                                eff_acc,
                            )

                    if item_data.unit_cost is not None:
                        if to_decimal(item_data.unit_cost) < Decimal("1.00"):
                            raise AppException(
                                f"Item #{item.id}: Valid unit_cost (>= 1.00) is required.",
                                status_code=422,
                            )
                        item.unit_cost = item_data.unit_cost

                    if item_data.batch_number is not None:
                        item.batch_number = item_data.batch_number

                    if item_data.expiry_date is not None:
                        item.expiry_date = item_data.expiry_date

                    if item_data.remarks is not None:
                        item.remarks = item_data.remarks

            return self.repo.update(grn)
        except Exception:
            self.db.rollback()
            raise

    def delete(
        self,
        tenant_id: int,
        grn_id: int,
        user=None,
    ) -> dict:
        self.get(
            tenant_id=tenant_id,
            grn_id=grn_id,
            user=user,
        )

        validator = ReceivingValidationService(self.db)
        try:
            grn, _po = validator.lock_grn_and_linked_po(tenant_id, grn_id)

            if grn.status == "received":
                raise ConflictException("Cannot delete a GRN that has already been received into inventory")

            self.repo.delete(grn)
            return {
                "success": True,
                "message": "GRN deleted successfully",
                "id": grn_id,
            }
        except Exception:
            self.db.rollback()
            raise

    def history(
        self,
        tenant_id: int,
        grn_id: int,
        user=None,
    ) -> dict:
        grn = self.get(
            tenant_id=tenant_id,
            grn_id=grn_id,
            user=user,
        )

        timeline = [
            {
                "event": "GRN Created",
                "timestamp": grn.created_at,
                "performed_by": grn.created_by_name or "System Operator",
                "details": f"GRN #{grn.grn_number} initialized in pending state with {grn.total_items_count} item(s)",
            }
        ]

        if grn.received_at:
            timeline.append({
                "event": "GRN Received & Stock Inwarded",
                "timestamp": grn.received_at,
                "performed_by": grn.received_by_name or "Warehouse Incharge",
                "details": f"Inwarded {grn.total_accepted_quantity} accepted units into inventory valuation",
            })
        elif grn.status == "rejected":
            timeline.append({
                "event": "GRN Rejected",
                "timestamp": grn.updated_at,
                "performed_by": grn.received_by_name or "Warehouse Inspector",
                "details": grn.rejection_reason or "Shipment rejected during receipt",
            })

        return {
            "grn_id": grn.id,
            "grn_number": grn.grn_number,
            "status": grn.status,
            "created_at": grn.created_at,
            "received_at": grn.received_at,
            "updated_at": grn.updated_at,
            "created_by_name": grn.created_by_name,
            "received_by_name": grn.received_by_name,
            "rejection_reason": grn.rejection_reason,
            "timeline": timeline,
        }

    def print_grn(
        self,
        tenant_id: int,
        grn_id: int,
        user=None,
    ) -> bytes:
        return self.generate_pdf(
            tenant_id=tenant_id,
            grn_id=grn_id,
            user=user,
        )

    def generate_slip_html(
        self,
        tenant_id: int,
        grn_id: int,
        user=None,
    ) -> str:
        grn = self.get(tenant_id, grn_id, user=user)

        rows_html = ""
        for idx, item in enumerate(grn.items, start=1):
            batch_str = item.batch_number or "-"
            exp_str = item.expiry_date.strftime("%d-%m-%Y") if item.expiry_date else "-"
            cost_str = f"₹{item.unit_cost:.2f}" if item.unit_cost is not None else "-"
            accepted = item.accepted_quantity if item.accepted_quantity is not None else item.received_quantity
            rejected = item.rejected_quantity or 0
            rows_html += f"""
            <tr>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: center;">{idx}</td>
                <td style="border: 1px solid #ddd; padding: 8px;"><strong>{item.product_name or 'N/A'}</strong><br><small style="color: #666;">SKU: {item.product_sku or '-'}</small></td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: center;">{batch_str}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: center;">{exp_str}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right;">{item.ordered_quantity}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right;">{item.received_quantity}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right; color: green; font-weight: bold;">{accepted}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right; color: red;">{rejected}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right;">{cost_str}</td>
            </tr>
            """

        destination = grn.warehouse_name or grn.store_name or "Main Storage"
        status_color = "#28a745" if grn.status == "received" else ("#dc3545" if grn.status == "rejected" else "#ffc107")

        html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Goods Received Note - {grn.grn_number}</title>
    <style>
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; margin: 20px; color: #333; }}
        @media print {{
            .no-print {{ display: none !important; }}
            body {{ margin: 0; padding: 10px; }}
            @page {{ size: A4; margin: 10mm; }}
        }}
        .action-bar {{
            position: sticky;
            top: 0;
            background: #1e293b;
            color: #f8fafc;
            padding: 12px 20px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-radius: 8px;
            margin-bottom: 24px;
            box-shadow: 0 4px 12px rgba(0,0,0,0.15);
            z-index: 1000;
        }}
        .action-title {{ display: flex; align-items: center; gap: 10px; font-size: 14px; }}
        .action-badge {{ background: #3b82f6; color: white; padding: 2px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; }}
        .action-buttons {{ display: flex; gap: 10px; align-items: center; }}
        .btn {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 7px 14px;
            border-radius: 6px;
            font-size: 13px;
            font-weight: 600;
            cursor: pointer;
            text-decoration: none;
            border: none;
            transition: all 0.2s;
        }}
        .btn-print {{ background: #3b82f6; color: white; }}
        .btn-print:hover {{ background: #2563eb; }}
        .btn-download {{ background: #10b981; color: white; }}
        .btn-download:hover {{ background: #059669; }}
        .btn-preview {{ background: #6366f1; color: white; }}
        .btn-preview:hover {{ background: #4f46e5; }}
        .btn-csv {{ background: #475569; color: white; }}
        .btn-csv:hover {{ background: #334155; }}

        .header {{ display: flex; justify-content: space-between; border-bottom: 2px solid #0056b3; padding-bottom: 10px; margin-bottom: 20px; }}
        .title {{ font-size: 24px; font-weight: bold; color: #0056b3; }}
        .badge {{ display: inline-block; padding: 4px 10px; border-radius: 4px; font-weight: bold; color: white; background: {status_color}; text-transform: uppercase; font-size: 12px; }}
        .meta-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 15px; margin-bottom: 20px; background: #f8f9fa; padding: 15px; border-radius: 6px; }}
        table {{ width: 100%; border-collapse: collapse; margin-bottom: 25px; }}
        th {{ background: #f1f3f5; border: 1px solid #ddd; padding: 10px; text-align: left; font-size: 13px; }}
        .signatures {{ display: flex; justify-content: space-between; margin-top: 50px; padding-top: 20px; }}
        .sign-box {{ width: 220px; border-top: 1px solid #333; text-align: center; font-size: 13px; padding-top: 5px; }}
        .barcode-box {{ font-family: monospace; font-size: 18px; letter-spacing: 4px; border: 1px dashed #666; padding: 6px; display: inline-block; background: #fff; }}
    </style>
</head>
<body>
    <div class="action-bar no-print">
        <div class="action-title">
            <span class="action-badge">PRINT PREVIEW</span>
            <span>Goods Received Note: <strong>{grn.grn_number}</strong></span>
        </div>
        <div class="action-buttons">
            <button onclick="window.print()" class="btn btn-print">
                🖨️ Print Slip
            </button>
            <a href="/api/v1/grn/{grn.id}/download-pdf" class="btn btn-download">
                ⬇️ Download PDF
            </a>
            <a href="/api/v1/grn/{grn.id}/download-pdf?mode=preview" target="_blank" class="btn btn-preview">
                👁️ PDF Preview
            </a>
            <a href="/api/v1/grn/export" class="btn btn-csv">
                📊 Export CSV
            </a>
        </div>
    </div>

    <div class="header">
        <div>
            <div class="title">GOODS RECEIVED NOTE (GRN)</div>
            <div class="barcode-box">*{grn.grn_number}*</div>
        </div>
        <div style="text-align: right;">
            <div><span class="badge">{grn.status}</span></div>
            <div style="margin-top: 5px; font-size: 13px; color: #666;">Date: {grn.created_at.strftime("%d-%m-%Y %H:%M")}</div>
        </div>
    </div>

    <div class="meta-grid">
        <div>
            <strong>Supplier / Vendor:</strong> {grn.supplier_name or 'Direct Inward'}<br>
            <strong>PO Number:</strong> {grn.purchase_order_number or 'N/A'}<br>
            <strong>Invoice / DC No:</strong> {grn.invoice_number or 'N/A'} {f"({grn.invoice_date.strftime('%d-%m-%Y')})" if grn.invoice_date else ''}<br>
        </div>
        <div>
            <strong>Destination Location:</strong> {destination}<br>
            <strong>Transporter / Vehicle:</strong> {grn.transporter_name or 'N/A'} {f"[{grn.vehicle_number}]" if grn.vehicle_number else ''}<br>
            <strong>Received By:</strong> {grn.received_by_name or 'Pending Inspection'}<br>
        </div>
    </div>

    <table>
        <thead>
            <tr>
                <th style="width: 40px; text-align: center;">#</th>
                <th>Product Description</th>
                <th style="text-align: center;">Batch</th>
                <th style="text-align: center;">Expiry</th>
                <th style="text-align: right;">Ordered</th>
                <th style="text-align: right;">Received</th>
                <th style="text-align: right;">Accepted</th>
                <th style="text-align: right;">Rejected</th>
                <th style="text-align: right;">Unit Cost</th>
            </tr>
        </thead>
        <tbody>
            {rows_html}
        </tbody>
        <tfoot>
            <tr style="background: #f8f9fa; font-weight: bold;">
                <td colspan="4" style="border: 1px solid #ddd; padding: 8px; text-align: right;">Total:</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right;">{grn.total_ordered_quantity}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right;">{grn.total_received_quantity}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right; color: green;">{grn.total_accepted_quantity}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right; color: red;">{grn.total_rejected_quantity}</td>
                <td style="border: 1px solid #ddd; padding: 8px; text-align: right;">₹{grn.total_cost_value:.2f}</td>
            </tr>
        </tfoot>
    </table>

    <div class="signatures">
        <div class="sign-box">Transporter / Driver Signature</div>
        <div class="sign-box">QC Inspector Signature</div>
        <div class="sign-box">Warehouse Incharge Signature</div>
    </div>
</body>
</html>
"""
        return html

    def generate_pdf(
        self,
        tenant_id: int,
        grn_id: int,
        user=None,
    ) -> bytes:
        grn = self.get(tenant_id, grn_id, user=user)

        from app.services.document_settings_service import DocumentSettingsService
        branding = None
        try:
            branding = DocumentSettingsService(self.db).resolve_branding(
                tenant_id=tenant_id,
                store_id=grn.store_id,
            )
        except Exception:
            branding = None

        buffer = io.BytesIO()
        c = GRNNumberedCanvas(buffer, pagesize=A4)
        if branding and branding.footer_text:
            c.footer_left = f"{branding.footer_text} | Retail-OS Inward Logistics"
        c.printed_at = datetime.now().strftime("%d-%m-%Y %H:%M")

        width, height = A4
        margin_left = 15 * mm
        margin_right = width - 15 * mm
        y = height - 15 * mm

        # ---------------------------------------------------------
        # 1. Organization / Company Header
        # ---------------------------------------------------------
        biz_name = (
            (branding.business_name if branding and branding.business_name else None)
            or grn.store_name
            or "Retail-OS Store"
        )
        c.setFont("Helvetica-Bold", 14)
        c.setFillColorRGB(0.06, 0.46, 0.43)  # #0F766E
        c.drawString(margin_left, y, str(biz_name)[:50])

        c.setFont("Helvetica-Bold", 8.5)
        c.setFillColorRGB(0.38, 0.44, 0.52)
        c.drawRightString(margin_right, y, "INWARD LOGISTICS & RECEIVING")
        y -= 4.5 * mm

        if branding and branding.address:
            c.setFont("Helvetica", 8)
            c.setFillColorRGB(0.25, 0.3, 0.35)
            c.drawString(margin_left, y, str(branding.address)[:90])
            y -= 3.8 * mm

        contact_parts = []
        if branding and branding.phone:
            contact_parts.append(f"Phone: {branding.phone}")
        if branding and branding.email:
            contact_parts.append(f"Email: {branding.email}")
        if branding and getattr(branding, "website", None):
            contact_parts.append(f"Web: {branding.website}")

        if contact_parts:
            c.setFont("Helvetica", 7.5)
            c.setFillColorRGB(0.4, 0.45, 0.5)
            c.drawString(margin_left, y, " | ".join(contact_parts)[:95])
            y -= 3.8 * mm

        if branding and branding.show_gstin and branding.gstin:
            c.setFont("Helvetica-Bold", 8)
            c.setFillColorRGB(0.06, 0.46, 0.43)
            c.drawString(margin_left, y, f"GSTIN: {branding.gstin}")
            y -= 3.8 * mm

        # Divider line under company header
        y -= 1.5 * mm
        c.setStrokeColorRGB(0.8, 0.84, 0.88)
        c.setLineWidth(1)
        c.line(margin_left, y, margin_right, y)
        y -= 5 * mm

        # ---------------------------------------------------------
        # 2. Document Title & Status Section
        # ---------------------------------------------------------
        c.setFont("Helvetica-Bold", 14)
        c.setFillColorRGB(0.0, 0.34, 0.7)  # #0056B3
        c.drawString(margin_left, y, "GOODS RECEIVED NOTE (GRN)")

        # Status badge
        c.setFont("Helvetica-Bold", 9.5)
        status_text = (grn.status or "PENDING").upper()
        if grn.status == "received":
            c.setFillColorRGB(0.09, 0.64, 0.29)  # Green #16A34A
        elif grn.status == "rejected":
            c.setFillColorRGB(0.86, 0.15, 0.15)  # Red #DC2626
        else:
            c.setFillColorRGB(0.85, 0.47, 0.02)  # Amber #D97706
        c.drawRightString(margin_right, y, f"STATUS: {status_text}")

        # Subheader: GRN Number & Date
        y -= 5 * mm
        c.setFillColorRGB(0.2, 0.25, 0.3)
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(margin_left, y, f"GRN Number: {grn.grn_number}")
        date_str = grn.created_at.strftime("%d-%m-%Y %H:%M") if grn.created_at else ""
        c.setFont("Helvetica", 8.5)
        c.drawRightString(margin_right, y, f"Date: {date_str}")

        # Horizontal separator line
        y -= 3.5 * mm
        c.setStrokeColorRGB(0.88, 0.9, 0.93)
        c.setLineWidth(0.75)
        c.line(margin_left, y, margin_right, y)

        # ---------------------------------------------------------
        # 3. Meta Grid
        # ---------------------------------------------------------
        y -= 5.5 * mm
        c.setFont("Helvetica-Bold", 8.5)
        c.setFillColorRGB(0.15, 0.2, 0.25)
        c.drawString(margin_left, y, "Supplier / Vendor:")
        c.drawString(margin_left + 95 * mm, y, "Destination Location:")

        y -= 3.8 * mm
        c.setFont("Helvetica", 8)
        c.setFillColorRGB(0.3, 0.35, 0.4)
        c.drawString(margin_left, y, str(grn.supplier_name or "Direct Inward")[:45])
        dest = grn.warehouse_name or grn.store_name or "Main Storage"
        c.drawString(margin_left + 95 * mm, y, str(dest)[:45])

        y -= 4.5 * mm
        c.setFont("Helvetica-Bold", 8.5)
        c.setFillColorRGB(0.15, 0.2, 0.25)
        c.drawString(margin_left, y, "PO Number / Invoice:")
        c.drawString(margin_left + 95 * mm, y, "Transporter / Vehicle:")

        y -= 3.8 * mm
        c.setFont("Helvetica", 8)
        c.setFillColorRGB(0.3, 0.35, 0.4)
        po_info = f"PO: {grn.purchase_order_number or 'N/A'}"
        if grn.invoice_number:
            po_info += f" | Inv: {grn.invoice_number}"
        c.drawString(margin_left, y, po_info[:48])
        trans_info = f"{grn.transporter_name or 'N/A'}"
        if grn.vehicle_number:
            trans_info += f" [{grn.vehicle_number}]"
        c.drawString(margin_left + 95 * mm, y, trans_info[:48])

        y -= 4.5 * mm
        c.setFont("Helvetica-Bold", 8.5)
        c.setFillColorRGB(0.15, 0.2, 0.25)
        c.drawString(margin_left, y, "Received By:")
        c.drawString(margin_left + 95 * mm, y, "Receipt Time:")

        y -= 3.8 * mm
        c.setFont("Helvetica", 8)
        c.setFillColorRGB(0.3, 0.35, 0.4)
        c.drawString(margin_left, y, str(grn.received_by_name or "Pending Verification"))
        rcv_str = grn.received_at.strftime("%d-%m-%Y %H:%M") if grn.received_at else (date_str or "Pending")
        c.drawString(margin_left + 95 * mm, y, rcv_str)

        # Separator line before table
        y -= 5 * mm
        c.setStrokeColorRGB(0.85, 0.88, 0.92)
        c.line(margin_left, y, margin_right, y)

        # ---------------------------------------------------------
        # 4. Table Header & Items
        # ---------------------------------------------------------
        def draw_table_header(curr_y: float) -> float:
            c.setFillColorRGB(0.95, 0.96, 0.98)
            c.rect(margin_left, curr_y - 2 * mm, margin_right - margin_left, 7 * mm, fill=1, stroke=0)
            c.setFont("Helvetica-Bold", 8)
            c.setFillColorRGB(0.15, 0.2, 0.25)
            c.drawString(margin_left + 2 * mm, curr_y, "#")
            c.drawString(margin_left + 8 * mm, curr_y, "Product / SKU")
            c.drawString(margin_left + 65 * mm, curr_y, "Batch")
            c.drawString(margin_left + 95 * mm, curr_y, "Expiry")
            c.drawRightString(margin_left + 120 * mm, curr_y, "Ordered")
            c.drawRightString(margin_left + 138 * mm, curr_y, "Accepted")
            c.drawRightString(margin_left + 155 * mm, curr_y, "Rejected")
            c.drawRightString(margin_right - 2 * mm, curr_y, "Cost (INR)")
            return curr_y - 6 * mm

        y -= 6 * mm
        y = draw_table_header(y)

        c.setFont("Helvetica", 8)
        c.setFillColorRGB(0.2, 0.25, 0.3)

        for idx, item in enumerate(grn.items, start=1):
            if y < 45 * mm:
                c.showPage()
                y = height - 20 * mm
                y = draw_table_header(y)
                c.setFont("Helvetica", 8)
                c.setFillColorRGB(0.2, 0.25, 0.3)

            c.drawString(margin_left + 2 * mm, y, str(idx))
            p_desc = f"{item.product_name or 'Product'} ({item.product_sku or ''})"[:32]
            c.drawString(margin_left + 8 * mm, y, p_desc)
            c.drawString(margin_left + 65 * mm, y, str(item.batch_number or "-")[:15])
            exp_str = item.expiry_date.strftime("%d-%m-%Y") if item.expiry_date else "-"
            c.drawString(margin_left + 95 * mm, y, exp_str)
            c.drawRightString(margin_left + 120 * mm, y, str(item.ordered_quantity))
            accepted = item.accepted_quantity if item.accepted_quantity is not None else item.received_quantity
            c.drawRightString(margin_left + 138 * mm, y, str(accepted))
            c.drawRightString(margin_left + 155 * mm, y, str(item.rejected_quantity or 0))
            cost_str = f"{item.unit_cost:.2f}" if item.unit_cost is not None else "-"
            c.drawRightString(margin_right - 2 * mm, y, cost_str)
            y -= 5 * mm

        # Summary line
        y -= 2 * mm
        c.setStrokeColorRGB(0.7, 0.7, 0.7)
        c.line(margin_left, y, margin_right, y)
        y -= 5 * mm
        c.setFont("Helvetica-Bold", 8.5)
        c.setFillColorRGB(0.1, 0.15, 0.2)
        c.drawString(margin_left + 8 * mm, y, "TOTALS:")
        c.drawRightString(margin_left + 120 * mm, y, str(grn.total_ordered_quantity))
        c.drawRightString(margin_left + 138 * mm, y, str(grn.total_accepted_quantity))
        c.drawRightString(margin_left + 155 * mm, y, str(grn.total_rejected_quantity))
        c.drawRightString(margin_right - 2 * mm, y, f"INR {grn.total_cost_value:.2f}")

        # ---------------------------------------------------------
        # 5. Signatures Block
        # ---------------------------------------------------------
        if y < 40 * mm:
            c.showPage()
            y = height - 30 * mm

        sig_y = max(y - 20 * mm, 28 * mm)
        c.setStrokeColorRGB(0.35, 0.4, 0.45)
        c.setLineWidth(0.5)

        box_width = 45 * mm
        c.line(margin_left, sig_y, margin_left + box_width, sig_y)
        c.line(margin_left + 65 * mm, sig_y, margin_left + 65 * mm + box_width, sig_y)
        c.line(margin_right - box_width, sig_y, margin_right, sig_y)

        c.setFont("Helvetica", 7.5)
        c.setFillColorRGB(0.25, 0.3, 0.35)
        c.drawCentredString(margin_left + box_width / 2, sig_y - 4 * mm, "Driver / Carrier Signature")
        c.drawCentredString(margin_left + 65 * mm + box_width / 2, sig_y - 4 * mm, "QC Inspector Signature")
        c.drawCentredString(margin_right - box_width / 2, sig_y - 4 * mm, "Warehouse Incharge Signature")

        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer.getvalue()

    def export_csv(
        self,
        tenant_id: int,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        status: Optional[str] = None,
        store_id: Optional[int] = None,
        user=None,
    ) -> str:
        grns = self.list(
            tenant_id=tenant_id,
            from_date=from_date,
            to_date=to_date,
            status=status,
            store_id=store_id,
            user=user,
        )

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "GRN Number",
            "Date",
            "Status",
            "PO Number",
            "Supplier",
            "Destination",
            "Invoice Number",
            "Invoice Date",
            "Vehicle Number",
            "Transporter",
            "Total Items",
            "Total Ordered Qty",
            "Total Received Qty",
            "Total Accepted Qty",
            "Total Rejected Qty",
            "Total Cost Value (INR)",
            "Created By",
            "Received By",
        ])

        for g in grns:
            dest = g.warehouse_name or g.store_name or "Main"
            writer.writerow([
                g.grn_number,
                g.created_at.strftime("%Y-%m-%d %H:%M"),
                g.status,
                g.purchase_order_number or "",
                g.supplier_name or "",
                dest,
                g.invoice_number or "",
                g.invoice_date.strftime("%Y-%m-%d") if g.invoice_date else "",
                g.vehicle_number or "",
                g.transporter_name or "",
                g.total_items_count,
                g.total_ordered_quantity,
                g.total_received_quantity,
                g.total_accepted_quantity,
                g.total_rejected_quantity,
                f"{g.total_cost_value:.2f}",
                g.created_by_name or "",
                g.received_by_name or "",
            ])

        return output.getvalue()

    def generate_excel(self, tenant_id: int, grn_id: int, user=None) -> bytes:
        from app.services.excel_export_service import ExcelExportService

        grn = self.get(tenant_id, grn_id, user=user)
        supplier_name = grn.purchase_order.supplier.name if grn.purchase_order and grn.purchase_order.supplier else "N/A"
        destination = grn.warehouse.name if grn.warehouse else (grn.store.name if grn.store else "N/A")

        metadata = {
            "GRN Number": grn.grn_number,
            "PO Number": grn.purchase_order.order_number if grn.purchase_order else "N/A",
            "Supplier": supplier_name,
            "Destination": destination,
            "Status": grn.status.upper(),
            "Date": grn.created_at.strftime("%Y-%m-%d %H:%M") if grn.created_at else "N/A",
            "Invoice No": grn.invoice_number or "N/A",
            "Vehicle No": grn.vehicle_number or "N/A",
        }
        total_ordered = sum(it.ordered_quantity or 0 for it in grn.items)
        total_received = sum(it.received_quantity or 0 for it in grn.items)
        total_rejected = sum(it.rejected_quantity or 0 for it in grn.items)
        kpis = [
            {"label": "Ordered Qty", "value": total_ordered},
            {"label": "Received Qty", "value": total_received},
            {"label": "Rejected Qty", "value": total_rejected},
        ]
        headers = [
            "S.No",
            "Product Name",
            "SKU",
            "Batch Number",
            "Ordered Qty",
            "Received Qty",
            "Rejected Qty",
            "Unit Cost (INR)",
            "Total Cost (INR)",
        ]
        rows = []
        for idx, item in enumerate(grn.items, 1):
            p_name = item.product.name if item.product else f"Product #{item.product_id}"
            sku = item.product.sku if item.product else ""
            unit_cost = float(item.unit_cost or 0)
            total_cost = unit_cost * float(item.received_quantity or 0)
            rows.append([
                idx,
                p_name,
                sku,
                item.batch_number or "-",
                item.ordered_quantity or 0,
                item.received_quantity or 0,
                item.rejected_quantity or 0,
                unit_cost,
                total_cost,
            ])

        sheet_title = f"GRN-{grn.grn_number[-12:]}"
        wb = ExcelExportService().create_report_workbook(
            sheet_title=sheet_title,
            headers=headers,
            rows=rows,
            metadata=metadata,
            kpis=kpis,
            report_type="blue",
        )
        stream = io.BytesIO()
        wb.save(stream)
        return stream.getvalue()

    def generate_single_csv(self, tenant_id: int, grn_id: int, user=None) -> bytes:
        import csv
        grn = self.get(tenant_id, grn_id, user=user)
        supplier_name = grn.purchase_order.supplier.name if grn.purchase_order and grn.purchase_order.supplier else "N/A"
        destination = grn.warehouse.name if grn.warehouse else (grn.store.name if grn.store else "N/A")

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["GOODS RECEIVED NOTE (GRN)"])
        writer.writerow(["GRN Number", grn.grn_number])
        writer.writerow(["PO Number", grn.purchase_order.order_number if grn.purchase_order else "N/A"])
        writer.writerow(["Supplier", supplier_name])
        writer.writerow(["Destination", destination])
        writer.writerow(["Status", grn.status.upper()])
        writer.writerow(["Date", grn.created_at.strftime("%Y-%m-%d %H:%M:%S") if grn.created_at else ""])
        writer.writerow(["Invoice Number", grn.invoice_number or ""])
        writer.writerow(["Vehicle Number", grn.vehicle_number or ""])
        writer.writerow([])
        writer.writerow([
            "S.No",
            "Product Name",
            "SKU",
            "Batch Number",
            "Ordered Qty",
            "Received Qty",
            "Rejected Qty",
            "Unit Cost (INR)",
            "Total Cost (INR)",
        ])
        for idx, item in enumerate(grn.items, 1):
            p_name = item.product.name if item.product else f"Product #{item.product_id}"
            sku = item.product.sku if item.product else ""
            unit_cost = float(item.unit_cost or 0)
            total_cost = unit_cost * float(item.received_quantity or 0)
            writer.writerow([
                idx,
                p_name,
                sku,
                item.batch_number or "-",
                item.ordered_quantity or 0,
                item.received_quantity or 0,
                item.rejected_quantity or 0,
                f"{unit_cost:.2f}",
                f"{total_cost:.2f}",
            ])
        return output.getvalue().encode("utf-8")

