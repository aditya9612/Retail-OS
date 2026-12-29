import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import io
import secrets
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import AppException, BadRequestException, ConflictException, NotFoundException
from app.core.security import enforce_single_store_access, resolve_authorized_store_id, resolve_effective_store_id
from app.models.purchase_order import (
    PurchaseOrder,
    PurchaseOrderItem,
)
from app.models.inventory import StockMovement
from app.models.product import Product
from app.models.store import Store
from app.models.supplier import Supplier
from app.models.warehouse import Warehouse
from app.models.grn import GRN

from app.repositories.purchase_order_repo import (
    PurchaseOrderRepository,
)
from app.services.document_number_service import DocumentNumberService
from app.services.inventory_service import InventoryService
from app.services.receiving_validation import (
    ReceivingValidationService,
    to_decimal,
    validate_and_resolve_receiving_item,
)
from app.schemas.inventory import StockInRequest
from app.utils.gst_engine import resolve_gst_rate
from app.utils.validators import normalize_uom, validate_quantity_for_uom

from app.schemas.purchase_order import (
    PurchaseOrderApproveRequest,
    PurchaseOrderCancelRequest,
    PurchaseOrderCreate,
    PurchaseOrderReceive,
    PurchaseOrderStatsResponse,
    PurchaseOrderStatusUpdate,
    PurchaseOrderUpdate,
    validate_po_cancellation_reason,
)


class PurchaseOrderService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = PurchaseOrderRepository(db)

    def _resolve_receiving_store_id(
        self,
        tenant_id: int,
        po: PurchaseOrder,
    ) -> int:
        """Resolves target store_id for stock-in from PO's store or warehouse."""
        if po.store_id:
            store = (
                self.db.query(Store)
                .filter(Store.id == po.store_id, Store.tenant_id == tenant_id, Store.is_active == True)
                .first()
            )
            if store:
                return store.id

        if po.warehouse_id:
            warehouse = (
                self.db.query(Warehouse)
                .filter(Warehouse.id == po.warehouse_id, Warehouse.tenant_id == tenant_id)
                .first()
            )
            if warehouse:
                if warehouse.store_id:
                    return warehouse.store_id

                # Standalone warehouse without linked store: auto-provision backing store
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

        main_store = (
            self.db.query(Store)
            .filter(Store.tenant_id == tenant_id, Store.is_active == True)
            .order_by(Store.is_main.desc(), Store.id.asc())
            .first()
        )
        if main_store:
            return main_store.id

        raise AppException("No active store or warehouse found for inventory receiving")

    def create_purchase_order(
        self,
        tenant_id: int,
        data: PurchaseOrderCreate,
        user_id: Optional[int] = None,
        user=None,
    ) -> PurchaseOrder:
        if user is not None:
            resolved_wh_store = None
            if data.warehouse_id is not None:
                wh = (
                    self.db.query(Warehouse)
                    .filter(Warehouse.id == data.warehouse_id, Warehouse.tenant_id == tenant_id)
                    .first()
                )
                if not wh:
                    raise NotFoundException("Warehouse not found")
                resolved_wh_store = wh.store_id
                if data.store_id is not None and resolved_wh_store is not None and data.store_id != resolved_wh_store:
                    raise ConflictException("Selected store_id does not match warehouse's assigned store")
            effective_store = resolve_authorized_store_id(
                self.db,
                user,
                data.store_id if data.store_id is not None else resolved_wh_store,
                allow_tenant_default=False,
                require_active=True,
                allow_unscoped_if_tenant_wide=(data.warehouse_id is not None),
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create purchase order for another store",
                not_found_msg="Store not found",
            )
            if data.store_id is None and effective_store is not None:
                data.store_id = effective_store
        supplier = (
            self.db.query(Supplier)
            .filter(
                Supplier.id == data.supplier_id,
                Supplier.tenant_id == tenant_id,
            )
            .first()
        )

        if not supplier:
            raise NotFoundException("Supplier not found")

        if not supplier.is_active:
            raise ConflictException(f"Supplier '{supplier.name}' is inactive or disabled")

        if data.store_id is not None:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == data.store_id,
                    Store.tenant_id == tenant_id,
                )
                .first()
            )
            if not store:
                raise NotFoundException("Store not found")
            if not store.is_active:
                raise ConflictException(f"Store '{store.name}' is inactive or deleted")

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
                raise NotFoundException("Warehouse not found")
            if not warehouse.is_active:
                raise ConflictException(f"Warehouse '{warehouse.name}' is inactive or disabled")

        # 1. Enforce at least 1 item and duplicate line item check
        if not data.items or len(data.items) == 0:
            raise ConflictException("Purchase order must contain at least one line item")

        seen_product_ids = set()
        for it in data.items:
            if it.product_id in seen_product_ids:
                raise ConflictException(
                    f"Duplicate product ID {it.product_id} in purchase order items. Combine quantities into a single item line."
                )
            seen_product_ids.add(it.product_id)

            if it.quantity is None or it.quantity <= 0:
                raise ConflictException(f"Item quantity must be greater than 0 for product {it.product_id}")

            unit_cost = it.unit_cost if it.unit_cost is not None else it.unit_price
            if unit_cost is not None and unit_cost < Decimal("0.00"):
                raise ConflictException(f"Unit cost cannot be negative for product {it.product_id}")

        # 2. Duplicate invoice number check per supplier and tenant
        invoice_val = getattr(data, "invoice_number", None)
        if invoice_val and str(invoice_val).strip():
            clean_inv = str(invoice_val).strip()
            existing_po_inv = (
                self.db.query(PurchaseOrder)
                .filter(
                    PurchaseOrder.tenant_id == tenant_id,
                    PurchaseOrder.supplier_id == data.supplier_id,
                    PurchaseOrder.is_deleted == False,
                    func.lower(PurchaseOrder.invoice_number) == clean_inv.lower(),
                )
                .first()
            )
            if existing_po_inv:
                raise ConflictException(
                    f"Purchase order with invoice number '{clean_inv}' already exists for this supplier (Order: {existing_po_inv.order_number})"
                )
            invoice_val = clean_inv
        else:
            invoice_val = None

        # 3. Anti-double-click / duplicate PO submission protection (15 seconds window)
        recent_cutoff = datetime.utcnow() - timedelta(seconds=15)
        recent_po = (
            self.db.query(PurchaseOrder)
            .filter(
                PurchaseOrder.tenant_id == tenant_id,
                PurchaseOrder.supplier_id == data.supplier_id,
                PurchaseOrder.store_id == data.store_id,
                PurchaseOrder.warehouse_id == data.warehouse_id,
                PurchaseOrder.created_at >= recent_cutoff,
                PurchaseOrder.is_deleted == False,
            )
            .first()
        )
        if recent_po and len(recent_po.items) == len(data.items):
            recent_ids = {item.product_id for item in recent_po.items}
            if recent_ids == seen_product_ids:
                raise ConflictException(
                    f"Duplicate purchase order submission detected. Identical purchase order '{recent_po.order_number}' was just created."
                )

        po = PurchaseOrder(
            tenant_id=tenant_id,
            supplier_id=data.supplier_id,
            store_id=data.store_id,
            warehouse_id=data.warehouse_id,
            invoice_number=invoice_val,
            order_number=DocumentNumberService(self.db).generate_purchase_order_number(
                tenant_id=tenant_id, store_id=data.store_id
            ),
            status="draft",
            notes=data.notes,
            expected_delivery_date=data.expected_delivery_date,
            created_by_id=user_id,
        )

        subtotal = Decimal("0.00")
        total_tax = Decimal("0.00")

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
                    f"Product #{item.product_id} not found"
                )

            product_uom = normalize_uom(getattr(product, "unit", None) or "pcs", allow_unknown=True)
            if "unit_of_measure" in item.model_fields_set and item.unit_of_measure is not None:
                req_uom = normalize_uom(item.unit_of_measure, allow_unknown=False)
                if req_uom != product_uom:
                    raise AppException(
                        f"Purchase order item unit_of_measure '{req_uom}' does not match product '{product.name}' unit '{product_uom}'",
                        status_code=422,
                    )
                resolved_uom = req_uom
            else:
                resolved_uom = product_uom

            try:
                validated_qty = validate_quantity_for_uom(
                    item.quantity,
                    unit=product_uom,
                    field_name=f"Quantity (product {item.product_id})",
                    allow_zero=False,
                    max_decimal_places=3,
                    max_value=Decimal("100000"),
                )
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc

            unit_cost = item.unit_cost if item.unit_cost is not None else item.unit_price
            if unit_cost is None:
                unit_cost = product.cost_price or Decimal("0.00")

            line_cost = validated_qty * unit_cost
            if "tax_rate" in item.model_fields_set and item.tax_rate is not None:
                tax_rate = Decimal(str(item.tax_rate))
            else:
                tax_rate = resolve_gst_rate(self.db, tenant_id, product)
            line_tax = (line_cost * tax_rate / Decimal("100.00")).quantize(Decimal("0.01"))
            line_total = line_cost + line_tax

            resolved_hsn = item.hsn_code if item.hsn_code else getattr(product, "hsn_code", None)

            po.items.append(
                PurchaseOrderItem(
                    product_id=item.product_id,
                    quantity=validated_qty,
                    unit_cost=unit_cost,
                    total_cost=line_total,
                    tax_rate=tax_rate,
                    tax_amount=line_tax,
                    hsn_code=resolved_hsn,
                    unit_of_measure=resolved_uom,
                )
            )

            subtotal += line_cost
            total_tax += line_tax

        discount = data.discount_amount or Decimal("0.00")
        if discount > subtotal:
            raise ConflictException(
                f"Discount amount ({discount}) cannot exceed subtotal ({subtotal})"
            )
        shipping = data.shipping_charges or Decimal("0.00")
        total_amount = max(Decimal("0.00"), subtotal + total_tax + shipping - discount)

        po.subtotal = subtotal
        po.tax_amount = total_tax
        po.discount_amount = discount
        po.shipping_charges = shipping
        po.total_amount = total_amount

        return self.repo.create(po)

    def list_purchase_orders(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        status: Optional[str] = None,
        supplier_id: Optional[int] = None,
        store_id: Optional[int] = None,
        warehouse_id: Optional[int] = None,
        search: Optional[str] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        delivery_from_date: Optional[date] = None,
        delivery_to_date: Optional[date] = None,
        user=None,
    ) -> list[PurchaseOrder]:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view purchase orders for another store",
            )
        skip = (page - 1) * page_size

        return self.repo.list_purchase_orders(
            tenant_id=tenant_id,
            skip=skip,
            limit=page_size,
            status=status,
            supplier_id=supplier_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            search=search,
            from_date=from_date,
            to_date=to_date,
            delivery_from_date=delivery_from_date,
            delivery_to_date=delivery_to_date,
        )

    def list_purchase_orders_with_counts(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        status: Optional[str] = None,
        supplier_id: Optional[int] = None,
        store_id: Optional[int] = None,
        warehouse_id: Optional[int] = None,
        search: Optional[str] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        delivery_from_date: Optional[date] = None,
        delivery_to_date: Optional[date] = None,
        user=None,
    ) -> dict:
        from app.utils.pagination import compute_total_pages
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view purchase orders for another store",
            )
        items = self.list_purchase_orders(
            tenant_id=tenant_id,
            page=page,
            page_size=page_size,
            status=status,
            supplier_id=supplier_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            search=search,
            from_date=from_date,
            to_date=to_date,
            delivery_from_date=delivery_from_date,
            delivery_to_date=delivery_to_date,
        )
        total = self.count_purchase_orders(
            tenant_id=tenant_id,
            status=status,
            supplier_id=supplier_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            search=search,
            from_date=from_date,
            to_date=to_date,
            delivery_from_date=delivery_from_date,
            delivery_to_date=delivery_to_date,
        )
        counts = self.repo.get_counts(tenant_id=tenant_id, store_id=store_id)
        return {
            "success": True,
            "message": "Purchase orders retrieved successfully" if items else "No purchase orders found",
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
            "counts": counts,
        }

    def count_purchase_orders(
        self,
        tenant_id: int,
        status: Optional[str] = None,
        supplier_id: Optional[int] = None,
        store_id: Optional[int] = None,
        warehouse_id: Optional[int] = None,
        search: Optional[str] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        delivery_from_date: Optional[date] = None,
        delivery_to_date: Optional[date] = None,
        user=None,
    ) -> int:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view purchase orders for another store",
            )
        return self.repo.count_purchase_orders(
            tenant_id=tenant_id,
            status=status,
            supplier_id=supplier_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            search=search,
            from_date=from_date,
            to_date=to_date,
            delivery_from_date=delivery_from_date,
            delivery_to_date=delivery_to_date,
        )

    def _enrich_po_received_batches(self, po: PurchaseOrder) -> PurchaseOrder:
        """Attach received batch_number, expiry_date, and batch breakdown from PO_RECEIVED stock movements."""
        if not po or not po.items:
            return po

        movements = (
            self.db.query(StockMovement)
            .options(joinedload(StockMovement.batch))
            .filter(
                StockMovement.tenant_id == po.tenant_id,
                StockMovement.movement_type == "PO_RECEIVED",
                StockMovement.reference_id == po.id,
            )
            .order_by(StockMovement.id.asc())
            .all()
        )

        batches_by_product: dict[int, list[dict]] = {}
        for mv in movements:
            b_no = mv.batch_number
            if not b_no:
                continue
            batches_by_product.setdefault(mv.product_id, []).append({
                "batch_number": b_no,
                "expiry_date": mv.expiry_date,
                "quantity": Decimal(str(mv.quantity or 0)),
            })

        for item in po.items:
            prod_batches = batches_by_product.get(item.product_id, [])
            item.received_batches = prod_batches
            if prod_batches:
                item.batch_number = prod_batches[-1]["batch_number"]
                item.expiry_date = prod_batches[-1]["expiry_date"]
            else:
                item.batch_number = None
                item.expiry_date = None

        return po

    def _enforce_po_store_access(self, purchase_order: PurchaseOrder, user) -> None:
        if user is None:
            return
        po_store_id = purchase_order.store_id or (
            purchase_order.warehouse.store_id if getattr(purchase_order, "warehouse", None) else None
        )
        enforce_single_store_access(
            self.db,
            user,
            po_store_id,
            cross_store_msg="Access denied: purchase order belongs to another store",
            not_found_msg="Purchase Order not found",
        )

    def _resolve_authorized_po(
        self,
        tenant_id: int,
        purchase_order_id: int,
        user=None,
        po: Optional[PurchaseOrder] = None,
    ) -> PurchaseOrder:
        if user is not None and user.tenant_id is not None and int(user.tenant_id) != int(tenant_id):
            raise NotFoundException("Purchase Order not found")
        if po is None or po.id != purchase_order_id or po.tenant_id != tenant_id:
            return self.get_purchase_order(tenant_id, purchase_order_id, user=user)
        self._enforce_po_store_access(po, user)
        return po

    def get_purchase_order(
        self,
        tenant_id: int,
        purchase_order_id: int,
        user=None,
    ) -> PurchaseOrder:
        purchase_order = self.repo.get_by_id(
            purchase_order_id,
            tenant_id,
        )

        if not purchase_order:
            raise NotFoundException(
                "Purchase Order not found"
            )

        self._enforce_po_store_access(purchase_order, user)

        return self._enrich_po_received_batches(purchase_order)

    def update_purchase_order(
        self,
        tenant_id: int,
        purchase_order_id: int,
        data: PurchaseOrderUpdate,
        user=None,
    ) -> PurchaseOrder:
        purchase_order = self.get_purchase_order(
            tenant_id,
            purchase_order_id,
            user=user,
        )
        if user is not None and data.store_id is not None:
            resolve_authorized_store_id(
                self.db,
                user,
                data.store_id,
                allow_tenant_default=False,
                require_active=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot move purchase order to another store",
                not_found_msg="Store not found",
            )

        if "status" in data.model_fields_set and data.status is not None:
            current_status = purchase_order.status
            new_status = data.status

            if current_status == "received":
                raise ConflictException(
                    f"Cannot change status of purchase order '{purchase_order.order_number}' from 'received' to '{new_status}'. Inwarded inventory cannot be reverted via status update."
                )

            if current_status == "cancelled":
                raise ConflictException(
                    f"Cannot change status of cancelled purchase order '{purchase_order.order_number}'"
                )

            if current_status == "partially_received":
                raise ConflictException(
                    f"Cannot revert purchase order in '{current_status}' status back to '{new_status}' as partial stock has already been inwarded"
                )

            if current_status == "draft":
                other_fields = data.model_fields_set - {"status"}
                if not other_fields:
                    raise ConflictException(
                        f"Purchase order '{purchase_order.order_number}' is already in 'draft' status"
                    )
            elif current_status != "approved":
                raise ConflictException(
                    f"Invalid status transition from '{current_status}' to '{new_status}'"
                )
            else:
                if purchase_order.total_received_quantity > 0:
                    raise ConflictException(
                        f"Cannot reopen purchase order '{purchase_order.order_number}' to 'draft' because stock has already been received"
                    )

                grn_count = (
                    self.db.query(GRN)
                    .filter(
                        GRN.tenant_id == tenant_id,
                        GRN.purchase_order_id == purchase_order_id,
                    )
                    .count()
                )
                if grn_count > 0:
                    raise ConflictException(
                        f"Cannot reopen purchase order '{purchase_order.order_number}' to 'draft': {grn_count} Goods Receipt Note(s) are linked to it"
                    )

                purchase_order.status = "draft"
                purchase_order.approved_by_id = None
                purchase_order.approved_at = None

        if purchase_order.status != "draft":
            raise ConflictException(
                f"Purchase order '{purchase_order.order_number}' is in '{purchase_order.status}' status and cannot be modified. Only draft orders can be updated."
            )

        if data.supplier_id is not None:
            supplier = (
                self.db.query(Supplier)
                .filter(
                    Supplier.id == data.supplier_id,
                    Supplier.tenant_id == tenant_id,
                )
                .first()
            )
            if not supplier:
                raise NotFoundException("Supplier not found")
            if not supplier.is_active:
                raise ConflictException(f"Supplier '{supplier.name}' is inactive or disabled")
            purchase_order.supplier_id = data.supplier_id

        if data.store_id is not None:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == data.store_id,
                    Store.tenant_id == tenant_id,
                )
                .first()
            )
            if not store:
                raise NotFoundException("Store not found")
            if not store.is_active:
                raise ConflictException(f"Store '{store.name}' is inactive or deleted")
            purchase_order.store_id = data.store_id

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
                raise NotFoundException("Warehouse not found")
            if not warehouse.is_active:
                raise ConflictException(f"Warehouse '{warehouse.name}' is inactive or disabled")
            if user is not None and warehouse.store_id is not None:
                resolve_authorized_store_id(
                    self.db,
                    user,
                    warehouse.store_id,
                    allow_tenant_default=False,
                    require_active=True,
                    missing_store_msg="Access denied: user has no assigned store",
                    cross_store_msg="Access denied: cannot move purchase order to another store",
                    not_found_msg="Store not found",
                )
            purchase_order.warehouse_id = data.warehouse_id
            if data.store_id is None and warehouse.store_id is not None:
                purchase_order.store_id = warehouse.store_id

        if data.notes is not None:
            purchase_order.notes = data.notes

        inv_update = getattr(data, "invoice_number", None)
        if inv_update is not None:
            clean_inv = str(inv_update).strip() if inv_update else ""
            if clean_inv:
                existing_po_inv = (
                    self.db.query(PurchaseOrder)
                    .filter(
                        PurchaseOrder.tenant_id == tenant_id,
                        PurchaseOrder.supplier_id == purchase_order.supplier_id,
                        PurchaseOrder.is_deleted == False,
                        func.lower(PurchaseOrder.invoice_number) == clean_inv.lower(),
                        PurchaseOrder.id != purchase_order_id,
                    )
                    .first()
                )
                if existing_po_inv:
                    raise ConflictException(
                        f"Purchase order with invoice number '{clean_inv}' already exists for this supplier (Order: {existing_po_inv.order_number})"
                    )
                purchase_order.invoice_number = clean_inv
            else:
                purchase_order.invoice_number = None

        if data.expected_delivery_date is not None:
            purchase_order.expected_delivery_date = data.expected_delivery_date

        if data.discount_amount is not None:
            purchase_order.discount_amount = data.discount_amount

        if data.shipping_charges is not None:
            purchase_order.shipping_charges = data.shipping_charges

        # Update items if provided in draft state
        if data.items is not None:
            if len(data.items) == 0:
                raise ConflictException("Purchase order must contain at least one line item")

            seen_ids = set()
            for it in data.items:
                if it.product_id in seen_ids:
                    raise ConflictException(f"Duplicate product ID {it.product_id} in purchase order items")
                seen_ids.add(it.product_id)

            purchase_order.items.clear()
            self.db.flush()

            subtotal = Decimal("0.00")
            total_tax = Decimal("0.00")

            for item in data.items:
                prod = (
                    self.db.query(Product)
                    .filter(Product.id == item.product_id, Product.tenant_id == tenant_id)
                    .first()
                )
                if not prod:
                    raise NotFoundException(f"Product #{item.product_id} not found")

                product_uom = normalize_uom(getattr(prod, "unit", None) or "pcs", allow_unknown=True)
                if "unit_of_measure" in item.model_fields_set and item.unit_of_measure is not None:
                    req_uom = normalize_uom(item.unit_of_measure, allow_unknown=False)
                    if req_uom != product_uom:
                        raise AppException(
                            f"Purchase order item unit_of_measure '{req_uom}' does not match product '{prod.name}' unit '{product_uom}'",
                            status_code=422,
                        )
                    resolved_uom = req_uom
                else:
                    resolved_uom = product_uom

                try:
                    validated_qty = validate_quantity_for_uom(
                        item.quantity,
                        unit=product_uom,
                        field_name=f"Quantity (product {item.product_id})",
                        allow_zero=False,
                        max_decimal_places=3,
                        max_value=Decimal("100000"),
                    )
                except ValueError as exc:
                    raise AppException(str(exc), status_code=422) from exc

                cost = item.unit_cost if item.unit_cost is not None else item.unit_price
                if cost is None:
                    cost = prod.cost_price or Decimal("0.00")

                line_cost = validated_qty * cost
                rate = item.tax_rate if item.tax_rate is not None else Decimal("0.00")
                line_tax = (line_cost * rate / Decimal("100.00")).quantize(Decimal("0.01"))
                line_tot = line_cost + line_tax

                purchase_order.items.append(
                    PurchaseOrderItem(
                        product_id=item.product_id,
                        quantity=validated_qty,
                        unit_cost=cost,
                        total_cost=line_tot,
                        tax_rate=rate,
                        tax_amount=line_tax,
                        hsn_code=item.hsn_code,
                        unit_of_measure=resolved_uom,
                    )
                )

                subtotal += line_cost
                total_tax += line_tax

            purchase_order.subtotal = subtotal
            purchase_order.tax_amount = total_tax
            discount = purchase_order.discount_amount or Decimal("0.00")
            if discount > subtotal:
                raise ConflictException(
                    f"Discount amount ({discount}) cannot exceed subtotal ({subtotal})"
                )
            shipping = purchase_order.shipping_charges or Decimal("0.00")
            purchase_order.total_amount = max(Decimal("0.00"), subtotal + total_tax + shipping - discount)
        else:
            discount = purchase_order.discount_amount or Decimal("0.00")
            subtotal = purchase_order.subtotal or Decimal("0.00")
            if discount > subtotal:
                raise ConflictException(
                    f"Discount amount ({discount}) cannot exceed subtotal ({subtotal})"
                )
            shipping = purchase_order.shipping_charges or Decimal("0.00")
            total_tax = purchase_order.tax_amount or Decimal("0.00")
            purchase_order.total_amount = max(Decimal("0.00"), subtotal + total_tax + shipping - discount)

        return self.repo.update(purchase_order)

    def receive_purchase_order(
        self,
        tenant_id: int,
        purchase_order_id: int,
        data: PurchaseOrderReceive,
        user=None,
    ) -> PurchaseOrder:
        # 0. Authorization & existence pre-check
        self.get_purchase_order(
            tenant_id,
            purchase_order_id,
            user=user,
        )

        validator = ReceivingValidationService(self.db)
        try:
            # 1. Lock PO & PO items deterministically
            purchase_order = validator.lock_purchase_order_and_items(tenant_id, purchase_order_id)

            po_status = (purchase_order.status or "").strip().lower()
            if po_status == "received":
                raise ConflictException(
                    f"Purchase order '{purchase_order.order_number}' has already been received in full"
                )

            if po_status == "cancelled":
                raise ConflictException(
                    f"Cannot receive cancelled purchase order '{purchase_order.order_number}'"
                )

            # 2. Block direct PO receipt whenever a GRN workflow exists for this PO
            validator.ensure_no_grn_for_direct_po_receive(tenant_id, purchase_order.id)

            breakdown_map = validator.get_po_quantities_map(
                tenant_id,
                purchase_order,
                lock_grns=True,
            )

            if getattr(data, "invoice_number", None) is not None:
                purchase_order.invoice_number = data.invoice_number

            target_store_id = self._resolve_receiving_store_id(tenant_id, purchase_order)
            inventory_service = InventoryService(self.db)
            resolved_notes = getattr(data, "notes", None)

            # 3. Validate all requested items (quantities, batch/expiry flags, unit_cost) before mutating inventory or PO items
            items_to_receive: list[tuple] = []

            if data.items:
                po_items_by_product = {po_item.product_id: po_item for po_item in purchase_order.items}
                for rec_item in data.items:
                    if rec_item.product_id not in po_items_by_product:
                        raise NotFoundException(
                            f"Product #{rec_item.product_id} is not part of purchase order '{purchase_order.order_number}'"
                        )

                    po_item = po_items_by_product[rec_item.product_id]
                    qty_dec = validator.validate_requested_quantity(
                        breakdown_map[po_item.product_id],
                        rec_item.quantity,
                    )

                    product = po_item.product or (
                        self.db.query(Product)
                        .filter(Product.id == po_item.product_id, Product.tenant_id == tenant_id)
                        .first()
                    )
                    if not product:
                        raise NotFoundException(f"Product #{po_item.product_id} not found")

                    if not getattr(product, "track_batch", False) and rec_item.batch_number is not None:
                        raise AppException(
                            f"Batch number cannot be provided for non-batch-tracked product '{product.name}'.",
                            status_code=422,
                        )

                    validated_item = validate_and_resolve_receiving_item(
                        product=product,
                        batch_number=rec_item.batch_number,
                        expiry_date=rec_item.expiry_date,
                        po_item=po_item,
                    )
                    items_to_receive.append((po_item, qty_dec, validated_item))
            else:
                for po_item in purchase_order.items:
                    remaining = breakdown_map[po_item.product_id].remaining_quantity
                    if remaining <= Decimal("0"):
                        continue

                    product = po_item.product or (
                        self.db.query(Product)
                        .filter(Product.id == po_item.product_id, Product.tenant_id == tenant_id)
                        .first()
                    )
                    if not product:
                        raise NotFoundException(f"Product #{po_item.product_id} not found")

                    validated_item = validate_and_resolve_receiving_item(
                        product=product,
                        batch_number=None,
                        expiry_date=None,
                        po_item=po_item,
                    )
                    items_to_receive.append((po_item, remaining, validated_item))

            if not items_to_receive:
                raise ConflictException(
                    "Received quantity exceeds the remaining purchase order quantity. No receivable balance remains."
                )

            # 4. Perform atomic stock-in and update PO item received_quantity
            for po_item, qty_dec, validated_item in items_to_receive:
                prod_obj = po_item.product or (
                    self.db.query(Product)
                    .filter(Product.id == po_item.product_id, Product.tenant_id == tenant_id)
                    .first()
                )
                try:
                    qty_dec = validate_quantity_for_uom(
                        qty_dec,
                        unit=getattr(prod_obj, "unit", "pcs") if prod_obj else "pcs",
                        field_name=f"Receive quantity (product {po_item.product_id})",
                        allow_zero=False,
                        max_decimal_places=3,
                        max_value=Decimal("100000"),
                    )
                except ValueError as exc:
                    raise AppException(str(exc), status_code=422) from exc

                stock_req_data = {
                    "store_id": target_store_id,
                    "product_id": po_item.product_id,
                    "quantity": qty_dec,
                    "supplier_id": purchase_order.supplier_id,
                    "unit_cost": validated_item.unit_cost,
                    "notes": resolved_notes or f"PO Received: {purchase_order.order_number}",
                }
                if validated_item.batch_number is not None:
                    stock_req_data["batch_number"] = validated_item.batch_number
                if validated_item.expiry_date is not None:
                    stock_req_data["expiry_date"] = validated_item.expiry_date

                inventory_service.stock_in(
                    tenant_id,
                    StockInRequest(**stock_req_data),
                    commit=False,
                    movement_type="PO_RECEIVED",
                    reference_id=purchase_order.id,
                    reference_type=purchase_order.order_number,
                    created_by=getattr(user, "id", None) if user else None,
                )

                updated_received = to_decimal(po_item.received_quantity) + qty_dec
                po_item.received_quantity = updated_received

            # 5. Synchronize PO status strictly from accepted/received quantities
            purchase_order.status = ReceivingValidationService.compute_po_status(purchase_order)

            if resolved_notes:
                purchase_order.notes = resolved_notes

            self.db.commit()
            self.db.refresh(purchase_order)
            try:
                from app.services.notification_events import emit_purchase_order_event
                emit_purchase_order_event(
                    self.db,
                    purchase_order=purchase_order,
                    event_type="received",
                    actor_user_id=getattr(user, "id", None) if user else None,
                )
            except Exception:
                pass
            return self._enrich_po_received_batches(purchase_order)
        except Exception:
            self.db.rollback()
            raise

    def update_purchase_order_status(
        self,
        tenant_id: int,
        purchase_order_id: int,
        data: PurchaseOrderStatusUpdate,
        user=None,
        user_id: Optional[int] = None,
    ) -> PurchaseOrder:
        purchase_order = self.get_purchase_order(
            tenant_id,
            purchase_order_id,
            user=user,
        )

        current_status = (purchase_order.status or "").strip().lower()
        new_status = (data.status or "").strip().lower()
        effective_user_id = user_id if user_id is not None else getattr(user, "id", None)

        if new_status in ("partially_received", "received"):
            raise ConflictException(
                "Use POST /purchase-orders/{purchase_order_id}/receive to receive items and update inventory"
            )

        if new_status not in ("draft", "approved", "cancelled"):
            raise ConflictException(
                f"Invalid status transition from '{current_status}' to '{new_status}'"
            )

        if new_status == "approved":
            if current_status != "draft":
                raise ConflictException(
                    f"Cannot approve purchase order '{purchase_order.order_number}': current status is '{current_status}' (must be 'draft')"
                )
            purchase_order.status = "approved"
            purchase_order.approved_by_id = effective_user_id
            purchase_order.approved_at = datetime.utcnow()
            approval_notes = getattr(data, "notes", None)
            if isinstance(approval_notes, str) and approval_notes.strip():
                existing_notes = purchase_order.notes or ""
                purchase_order.notes = f"{existing_notes}\n[Approved]: {approval_notes.strip()}".strip()

        elif new_status == "cancelled":
            if current_status in ("received", "partially_received") or purchase_order.total_received_quantity > 0:
                raise ConflictException(
                    f"Cannot cancel purchase order in '{current_status}' status because stock has already been inwarded"
                )
            if current_status == "cancelled":
                raise ConflictException(
                    f"Purchase order '{purchase_order.order_number}' is already cancelled"
                )
            if current_status not in ("draft", "approved"):
                raise ConflictException(
                    f"Invalid status transition from '{current_status}' to 'cancelled'"
                )

            try:
                validated_reason = validate_po_cancellation_reason(getattr(data, "reason", None))
            except ValueError as exc:
                raise AppException(str(exc), status_code=422) from exc

            grn_count = (
                self.db.query(GRN)
                .filter(
                    GRN.tenant_id == tenant_id,
                    GRN.purchase_order_id == purchase_order_id,
                )
                .count()
            )
            if grn_count > 0:
                raise ConflictException(
                    f"Cannot cancel purchase order: {grn_count} Goods Receipt Note(s) are linked to it"
                )

            purchase_order.status = "cancelled"
            purchase_order.cancelled_at = datetime.utcnow()
            purchase_order.cancellation_reason = validated_reason

        else:
            # new_status == "draft": reopen unreceived approved PO
            if current_status == "received":
                raise ConflictException(
                    f"Cannot change status of purchase order '{purchase_order.order_number}' from 'received' to '{new_status}'. Inwarded inventory cannot be reverted via status update."
                )
            if current_status == "cancelled":
                raise ConflictException(
                    f"Cannot change status of cancelled purchase order '{purchase_order.order_number}'"
                )
            if current_status == "partially_received":
                raise ConflictException(
                    f"Cannot revert purchase order in '{current_status}' status back to '{new_status}' as partial stock has already been inwarded"
                )
            if current_status == "draft":
                raise ConflictException(
                    f"Purchase order '{purchase_order.order_number}' is already in 'draft' status"
                )
            if current_status != "approved":
                raise ConflictException(
                    f"Invalid status transition from '{current_status}' to '{new_status}'"
                )
            if purchase_order.total_received_quantity > 0:
                raise ConflictException(
                    f"Cannot reopen purchase order '{purchase_order.order_number}' to 'draft' because stock has already been received"
                )

            grn_count = (
                self.db.query(GRN)
                .filter(
                    GRN.tenant_id == tenant_id,
                    GRN.purchase_order_id == purchase_order_id,
                )
                .count()
            )
            if grn_count > 0:
                raise ConflictException(
                    f"Cannot reopen purchase order '{purchase_order.order_number}' to 'draft': {grn_count} Goods Receipt Note(s) are linked to it"
                )

            purchase_order.status = "draft"
            purchase_order.approved_by_id = None
            purchase_order.approved_at = None

        try:
            updated_po = self.repo.update(purchase_order)
            if new_status in ("approved", "cancelled"):
                try:
                    from app.services.notification_events import emit_purchase_order_event
                    emit_purchase_order_event(
                        self.db,
                        purchase_order=updated_po,
                        event_type=new_status,
                        actor_user_id=effective_user_id,
                    )
                except Exception:
                    pass
            return updated_po
        except Exception:
            self.db.rollback()
            raise

    def approve_purchase_order(
        self,
        tenant_id: int,
        purchase_order_id: int,
        data: PurchaseOrderApproveRequest,
        user_id: Optional[int] = None,
        user=None,
    ) -> PurchaseOrder:
        return self.update_purchase_order_status(
            tenant_id=tenant_id,
            purchase_order_id=purchase_order_id,
            data=PurchaseOrderStatusUpdate(status="approved", notes=data.notes),
            user=user,
            user_id=user_id,
        )

    def cancel_purchase_order(
        self,
        tenant_id: int,
        purchase_order_id: int,
        data: PurchaseOrderCancelRequest,
        user=None,
    ) -> PurchaseOrder:
        return self.update_purchase_order_status(
            tenant_id=tenant_id,
            purchase_order_id=purchase_order_id,
            data=PurchaseOrderStatusUpdate(status="cancelled", reason=data.reason),
            user=user,
        )

    def delete_purchase_order(
        self,
        tenant_id: int,
        purchase_order_id: int,
        user=None,
    ) -> dict:
        purchase_order = self.get_purchase_order(
            tenant_id,
            purchase_order_id,
            user=user,
        )

        if purchase_order.status in ("received", "partially_received"):
            raise ConflictException(
                "Cannot delete purchase order: order has already been received and inventory updated"
            )

        if purchase_order.status == "approved":
            raise ConflictException(
                "Cannot delete an approved purchase order. Please cancel the purchase order instead to preserve audit logs."
            )

        grn_count = (
            self.db.query(GRN)
            .filter(
                GRN.tenant_id == tenant_id,
                GRN.purchase_order_id == purchase_order_id,
            )
            .count()
        )
        if grn_count > 0:
            raise ConflictException(
                f"Cannot delete purchase order: {grn_count} Goods Receipt Note(s) are linked to it"
            )

        order_number = purchase_order.order_number
        try:
            self.repo.delete(purchase_order)
            return {
                "id": purchase_order_id,
                "order_number": order_number,
            }
        except IntegrityError:
            self.db.rollback()
            raise ConflictException(
                "Cannot delete purchase order due to database constraints"
            )
        except Exception as exc:
            self.db.rollback()
            raise ConflictException(
                f"Cannot delete purchase order: {str(exc)}"
            )

    def get_stats(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ) -> PurchaseOrderStatsResponse:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view purchase order stats for another store",
            )
        q = (
            self.db.query(PurchaseOrder)
            .filter(
                PurchaseOrder.tenant_id == tenant_id,
                PurchaseOrder.is_deleted == False,
            )
        )
        if store_id is not None:
            q = q.filter(PurchaseOrder.store_id == store_id)
        orders = q.all()

        total_orders = len(orders)
        draft_orders = sum(1 for o in orders if o.status == "draft")
        approved_orders = sum(1 for o in orders if o.status == "approved")
        partially_received_orders = sum(1 for o in orders if o.status == "partially_received")
        received_orders = sum(1 for o in orders if o.status == "received")
        cancelled_orders = sum(1 for o in orders if o.status == "cancelled")

        total_order_value = sum((o.total_amount for o in orders if o.status != "cancelled"), Decimal("0.00"))

        # Total value of received merchandise
        total_received_value = Decimal("0.00")
        for o in orders:
            for item in o.items:
                if item.received_quantity and item.received_quantity > 0:
                    total_received_value += Decimal(str(item.received_quantity)) * item.unit_cost

        # Expected deliveries this week
        now = datetime.utcnow().date()
        week_end = now + timedelta(days=7)
        expected_deliveries = sum(
            1 for o in orders
            if o.expected_delivery_date and now <= o.expected_delivery_date <= week_end and o.status in ("approved", "partially_received")
        )

        return PurchaseOrderStatsResponse(
            total_orders=total_orders,
            draft_orders=draft_orders,
            approved_orders=approved_orders,
            partially_received_orders=partially_received_orders,
            received_orders=received_orders,
            cancelled_orders=cancelled_orders,
            total_order_value=total_order_value,
            total_received_value=total_received_value,
            expected_deliveries_this_week=expected_deliveries,
        )

    def get_linked_grns(
        self,
        tenant_id: int,
        purchase_order_id: int,
        user=None,
    ) -> list:
        # Verify PO exists
        self.get_purchase_order(tenant_id, purchase_order_id, user=user)

        grns = (
            self.db.query(GRN)
            .filter(
                GRN.tenant_id == tenant_id,
                GRN.purchase_order_id == purchase_order_id,
            )
            .order_by(GRN.created_at.desc())
            .all()
        )
        return grns

    def export_csv(
        self,
        tenant_id: int,
        status: Optional[str] = None,
        supplier_id: Optional[int] = None,
        store_id: Optional[int] = None,
        warehouse_id: Optional[int] = None,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
        user=None,
    ) -> str:
        if user is not None:
            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot export purchase orders for another store",
            )
        orders = self.repo.list_purchase_orders(
            tenant_id=tenant_id,
            skip=0,
            limit=5000,
            status=status,
            supplier_id=supplier_id,
            store_id=store_id,
            warehouse_id=warehouse_id,
            from_date=from_date,
            to_date=to_date,
        )

        output = io.StringIO()
        writer = csv.writer(output)

        headers = [
            "PO Number",
            "Order Date",
            "Status",
            "Supplier",
            "Destination",
            "Invoice / DC Number",
            "Expected Delivery Date",
            "Total Quantity",
            "Received Quantity",
            "Subtotal (INR)",
            "Tax (INR)",
            "Discount (INR)",
            "Shipping (INR)",
            "Total Amount (INR)",
        ]
        writer.writerow(headers)

        for po in orders:
            destination = po.store.name if po.store else (po.warehouse.name if po.warehouse else "N/A")
            writer.writerow([
                po.order_number,
                po.created_at.strftime("%Y-%m-%d %H:%M") if po.created_at else "",
                po.status.upper(),
                po.supplier.name if po.supplier else "N/A",
                destination,
                po.invoice_number or "",
                po.expected_delivery_date.strftime("%Y-%m-%d") if po.expected_delivery_date else "",
                po.total_quantity,
                po.total_received_quantity,
                f"{po.subtotal:.2f}",
                f"{po.tax_amount:.2f}",
                f"{po.discount_amount:.2f}",
                f"{po.shipping_charges:.2f}",
                f"{po.total_amount:.2f}",
            ])

        return output.getvalue()

    @staticmethod
    def _to_decimal(value: Any, default: str = "0.00") -> Decimal:
        """Safely convert numeric values to Decimal for export rendering."""
        if value is None or value == "":
            return Decimal(default)
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            return Decimal(default)

    @staticmethod
    def _sanitize_csv_cell(value: Any) -> Any:
        """Neutralize spreadsheet formula prefixes and strip null bytes in CSV cells."""
        if value is None:
            return ""
        if isinstance(value, str):
            cleaned = value.replace("\x00", "")
            if cleaned and cleaned[0] in ("=", "+", "-", "@", "\t", "\r"):
                return f"'{cleaned}"
            return cleaned
        return value

    def _validate_exportable_po(
        self,
        tenant_id: int,
        purchase_order_id: int,
        user=None,
        po: Optional[PurchaseOrder] = None,
    ) -> PurchaseOrder:
        """Validate PO ID, tenant ownership, order number, and line-item integrity prior to export."""
        if not isinstance(purchase_order_id, int) or purchase_order_id <= 0:
            raise BadRequestException("Purchase order ID must be a positive integer")

        po = self._resolve_authorized_po(tenant_id, purchase_order_id, user=user, po=po)

        if not po.order_number or not str(po.order_number).strip():
            raise BadRequestException("Purchase order is missing an order number and cannot be exported")

        if not po.items or len(po.items) == 0:
            raise BadRequestException(
                f"Purchase order '{po.order_number}' has no line items to export"
            )

        for item in po.items:
            if item.quantity is None or item.quantity <= 0:
                raise BadRequestException(
                    f"Purchase order '{po.order_number}' contains an item with invalid quantity"
                )
            unit_cost = self._to_decimal(item.unit_cost)
            if unit_cost < Decimal("0.00"):
                raise BadRequestException(
                    f"Purchase order '{po.order_number}' contains an item with negative unit cost"
                )

        return po

    def generate_pdf(
        self,
        tenant_id: int,
        purchase_order_id: int,
        user=None,
        po: Optional[PurchaseOrder] = None,
    ) -> bytes:
        from app.services.document_settings_service import DocumentSettingsService
        from app.services.document_renderer_service import DocumentRenderer

        po = self._validate_exportable_po(tenant_id, purchase_order_id, user=user, po=po)
        supplier = po.supplier
        store_id = po.store_id or (po.warehouse.store_id if getattr(po, "warehouse", None) else None)

        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )

        items_data = []
        for item in po.items:
            product_name = item.product.name if item.product else f"Product #{item.product_id}"
            sku = item.product.sku if item.product else ""
            items_data.append({
                "product_name": product_name,
                "sku": sku,
                "hsn_code": item.hsn_code,
                "quantity": item.quantity,
                "unit_cost": float(self._to_decimal(item.unit_cost)),
                "total_cost": float(self._to_decimal(item.total_cost)),
                "tax_rate": float(self._to_decimal(item.tax_rate)),
                "tax_amount": float(self._to_decimal(item.tax_amount)),
                "unit_of_measure": item.unit_of_measure or "pcs",
            })

        store_name = po.store.name if po.store else None
        warehouse_name = po.warehouse.name if po.warehouse else None
        dest_parts = [p for p in (store_name, warehouse_name) if p]
        destination = " / ".join(dest_parts) if dest_parts else None

        data = {
            "order_number": po.order_number,
            "po_number": po.order_number,
            "order_date": po.created_at,
            "expected_delivery_date": po.expected_delivery_date,
            "store_name": store_name,
            "warehouse_name": warehouse_name,
            "destination": destination,
            "invoice_number": po.invoice_number,
            "status": po.status or "draft",
            "notes": po.notes,
            "created_by_name": po.created_by_name,
            "approved_by_name": po.approved_by_name,
            "subtotal": float(self._to_decimal(po.subtotal)),
            "tax_amount": float(self._to_decimal(po.tax_amount)),
            "discount_amount": float(self._to_decimal(po.discount_amount)),
            "shipping_charges": float(self._to_decimal(po.shipping_charges)),
            "total_amount": float(self._to_decimal(po.total_amount)),
            "supplier": {
                "name": supplier.name if supplier else None,
                "phone": supplier.phone if supplier else None,
                "email": supplier.email if supplier else None,
                "address": supplier.address if supplier else None,
                "gstin": getattr(supplier, "gstin", None) if supplier else None,
            } if supplier else None,
            "items": items_data,
        }

        renderer = DocumentRenderer()
        return renderer.render("purchase_order", data, branding)

    def generate_excel(
        self,
        tenant_id: int,
        purchase_order_id: int,
        user=None,
        po: Optional[PurchaseOrder] = None,
    ) -> bytes:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
        from app.services.document_settings_service import DocumentSettingsService

        po = self._validate_exportable_po(tenant_id, purchase_order_id, user=user, po=po)
        store_id = po.store_id or (po.warehouse.store_id if getattr(po, "warehouse", None) else None)
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        supplier_name = po.supplier.name if po.supplier else "N/A"
        store_name = po.store.name if po.store else None
        warehouse_name = po.warehouse.name if po.warehouse else None
        dest_parts = [p for p in (store_name, warehouse_name) if p]
        destination = " / ".join(dest_parts) if dest_parts else "N/A"
        status_text = (po.status or "draft").upper()
        order_date_val = po.created_at.replace(tzinfo=None) if getattr(po.created_at, "tzinfo", None) else po.created_at
        expected_delivery_val = (
            po.expected_delivery_date.date()
            if isinstance(po.expected_delivery_date, datetime)
            else po.expected_delivery_date
        )
        invoice_str = po.invoice_number or "N/A"

        wb = openpyxl.Workbook()
        ws = wb.active
        safe_title = f"PO-{po.order_number[-12:]}"
        for bad_ch in (":", "/", "\\", "?", "*", "[", "]"):
            safe_title = safe_title.replace(bad_ch, "_")
        ws.title = safe_title[:31] or "Purchase Order"
        ws.views.sheetView[0].showGridLines = True

        # Purple Indigo Purchase Order theme palette
        primary_fill = PatternFill(start_color="6D28D9", end_color="6D28D9", fill_type="solid")
        secondary_fill = PatternFill(start_color="581C87", end_color="581C87", fill_type="solid")
        meta_lbl_fill = PatternFill(start_color="FAF5FF", end_color="FAF5FF", fill_type="solid")
        zebra_fill = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid")
        grand_total_fill = PatternFill(start_color="EDE9FE", end_color="EDE9FE", fill_type="solid")

        title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
        sub_banner_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        section_font = Font(name="Calibri", size=10.5, bold=True, color="FFFFFF")
        header_font = Font(name="Calibri", size=10.5, bold=True, color="FFFFFF")
        meta_lbl_font = Font(name="Calibri", size=10, bold=True, color="4C1D95")
        meta_val_font = Font(name="Calibri", size=10, bold=False, color="111827")
        data_font = Font(name="Calibri", size=10, bold=False, color="111827")
        total_lbl_font = Font(name="Calibri", size=10, bold=True, color="374151")
        grand_total_font = Font(name="Calibri", size=11, bold=True, color="4C1D95")

        thin_gray = Side(style="thin", color="CBD5E1")
        med_purple = Side(style="medium", color="6D28D9")
        cell_border = Border(left=thin_gray, right=thin_gray, top=thin_gray, bottom=thin_gray)
        grand_border = Border(left=thin_gray, right=thin_gray, top=med_purple, bottom=med_purple)

        num_cols = 12
        merged_full_rows: set[int] = set()

        # 1. Title & Sub-banner
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=num_cols)
        biz_label = f"{branding.business_name} - PURCHASE ORDER" if getattr(branding, "business_name", None) else "PURCHASE ORDER"
        c_title = ws.cell(row=1, column=1, value=biz_label)
        c_title.font = title_font
        c_title.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 28
        for col_i in range(1, num_cols + 1):
            ws.cell(row=1, column=col_i).fill = primary_fill
        merged_full_rows.add(1)

        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=num_cols)
        sub_parts = [f"PO Number: {po.order_number}", f"Status: {status_text}"]
        if getattr(branding, "address", None):
            sub_parts.append(str(branding.address))
        if getattr(branding, "phone", None):
            sub_parts.append(f"Tel: {branding.phone}")
        if getattr(branding, "email", None):
            sub_parts.append(f"Email: {branding.email}")
        if getattr(branding, "show_gstin", True) and getattr(branding, "gstin", None):
            sub_parts.append(f"GSTIN: {branding.gstin}")
        c_sub = ws.cell(row=2, column=1, value="   |   ".join(sub_parts))
        c_sub.font = sub_banner_font
        c_sub.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[2].height = 20
        for col_i in range(1, num_cols + 1):
            ws.cell(row=2, column=col_i).fill = secondary_fill
        merged_full_rows.add(2)

        # 2. Order Metadata Block
        curr_row = 4
        ws.merge_cells(start_row=curr_row, start_column=1, end_row=curr_row, end_column=num_cols)
        c_meta_hdr = ws.cell(row=curr_row, column=1, value="ORDER DETAILS")
        c_meta_hdr.font = section_font
        c_meta_hdr.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[curr_row].height = 22
        for col_i in range(1, num_cols + 1):
            ws.cell(row=curr_row, column=col_i).fill = secondary_fill
        merged_full_rows.add(curr_row)
        curr_row += 1

        total_qty_dec = Decimal(str(po.total_quantity or 0))
        meta_pairs = [
            ("PO Number", po.order_number, None, "Order Date", order_date_val if order_date_val else "N/A", "yyyy-mm-dd hh:mm" if order_date_val else None),
            ("Supplier", supplier_name, None, "Expected Delivery", expected_delivery_val if expected_delivery_val else "N/A", "yyyy-mm-dd" if expected_delivery_val else None),
            ("Destination", destination, None, "Invoice / DC No", invoice_str, None),
            ("Status", status_text, None, "Total Quantity", total_qty_dec, "#,##0.###"),
        ]
        for lbl_l, val_l, fmt_l, lbl_r, val_r, fmt_r in meta_pairs:
            ws.row_dimensions[curr_row].height = 20
            ws.merge_cells(start_row=curr_row, start_column=1, end_row=curr_row, end_column=2)
            ws.merge_cells(start_row=curr_row, start_column=3, end_row=curr_row, end_column=6)
            ws.merge_cells(start_row=curr_row, start_column=7, end_row=curr_row, end_column=8)
            ws.merge_cells(start_row=curr_row, start_column=9, end_row=curr_row, end_column=12)

            c1 = ws.cell(row=curr_row, column=1, value=lbl_l)
            c1.font = meta_lbl_font
            c1.fill = meta_lbl_fill
            c1.alignment = Alignment(horizontal="left", vertical="center", indent=1)

            c2 = ws.cell(row=curr_row, column=3, value=val_l)
            c2.font = meta_val_font
            c2.alignment = Alignment(horizontal="left", vertical="center", indent=1)
            if fmt_l:
                c2.number_format = fmt_l

            c3 = ws.cell(row=curr_row, column=7, value=lbl_r)
            c3.font = meta_lbl_font
            c3.fill = meta_lbl_fill
            c3.alignment = Alignment(horizontal="left", vertical="center", indent=1)

            c4 = ws.cell(row=curr_row, column=9, value=val_r)
            c4.font = meta_val_font
            c4.alignment = Alignment(horizontal="left", vertical="center", indent=1)
            if fmt_r:
                c4.number_format = fmt_r

            for col_i in range(1, num_cols + 1):
                ws.cell(row=curr_row, column=col_i).border = cell_border
                if col_i in (1, 2, 7, 8):
                    ws.cell(row=curr_row, column=col_i).fill = meta_lbl_fill
            merged_full_rows.add(curr_row)
            curr_row += 1

        curr_row += 1  # Blank spacer row

        # 3. Line Items Section Header + Highlighted Column Headings
        ws.merge_cells(start_row=curr_row, start_column=1, end_row=curr_row, end_column=num_cols)
        c_items_sec = ws.cell(row=curr_row, column=1, value="LINE ITEMS")
        c_items_sec.font = section_font
        c_items_sec.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[curr_row].height = 22
        for col_i in range(1, num_cols + 1):
            ws.cell(row=curr_row, column=col_i).fill = secondary_fill
        merged_full_rows.add(curr_row)
        curr_row += 1

        headers = [
            "S.No",
            "Product Name",
            "SKU",
            "Quantity",
            "Received Qty",
            "Remaining Qty",
            "Unit of Measure",
            "HSN Code",
            "Unit Cost (INR)",
            "Tax Rate (%)",
            "Tax Amount (INR)",
            "Total Cost (INR)",
        ]
        header_row = curr_row
        ws.row_dimensions[header_row].height = 25
        for col_idx, h_text in enumerate(headers, start=1):
            cell = ws.cell(row=header_row, column=col_idx, value=h_text)
            cell.font = header_font
            cell.fill = primary_fill
            cell.border = cell_border
            if col_idx in (1, 7, 8):
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx in (4, 5, 6, 9, 10, 11, 12):
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

        curr_row += 1
        ws.freeze_panes = f"A{curr_row}"

        for idx, item in enumerate(po.items, 1):
            p_name = item.product.name if item.product else f"Product #{item.product_id}"
            sku = (item.product.sku if item.product else "") or "-"
            ord_qty = Decimal(str(item.quantity or 0))
            rec_qty = Decimal(str(item.received_quantity or 0))
            rem_qty = max(Decimal("0"), ord_qty - rec_qty)
            hsn_val = item.hsn_code or (getattr(item.product, "hsn_code", None) if item.product else None) or "-"
            unit_cost = float(self._to_decimal(item.unit_cost))
            tax_rate = float(self._to_decimal(item.tax_rate))
            tax_amt = float(self._to_decimal(item.tax_amount))
            total_cost = float(self._to_decimal(item.total_cost))

            row_vals = [
                idx,
                p_name,
                sku,
                ord_qty,
                rec_qty,
                rem_qty,
                item.unit_of_measure or "pcs",
                hsn_val,
                unit_cost,
                tax_rate,
                tax_amt,
                total_cost,
            ]
            ws.row_dimensions[curr_row].height = 20
            use_zebra = (idx % 2 == 0)

            for col_idx, val in enumerate(row_vals, start=1):
                cell = ws.cell(row=curr_row, column=col_idx, value=val)
                cell.font = data_font
                cell.border = cell_border
                if use_zebra:
                    cell.fill = zebra_fill

                if col_idx == 1:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.number_format = "#,##0"
                elif col_idx in (4, 5, 6):
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "#,##0.###"
                elif col_idx in (7, 8):
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                elif col_idx in (9, 11, 12):
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "₹#,##0.00"
                elif col_idx == 10:
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                    cell.number_format = "0.00"
                else:
                    cell.alignment = Alignment(horizontal="left", vertical="center")
            curr_row += 1

        curr_row += 1  # Blank spacer row

        # 4. Summary Totals Section
        subtotal = float(self._to_decimal(po.subtotal))
        tax_amount = float(self._to_decimal(po.tax_amount))
        discount_amount = float(self._to_decimal(po.discount_amount))
        shipping_charges = float(self._to_decimal(po.shipping_charges))
        total_amount = float(self._to_decimal(po.total_amount))

        summary_rows = [
            ("Subtotal (INR)", subtotal, False),
            ("Tax Amount (INR)", tax_amount, False),
            ("Discount (INR)", discount_amount, False),
            ("Shipping Charges (INR)", shipping_charges, False),
            ("Grand Total (INR)", total_amount, True),
        ]
        for lbl, amt, is_grand in summary_rows:
            ws.row_dimensions[curr_row].height = 23 if is_grand else 20
            ws.merge_cells(start_row=curr_row, start_column=10, end_row=curr_row, end_column=11)
            c_lbl = ws.cell(row=curr_row, column=10, value=lbl)
            c_val = ws.cell(row=curr_row, column=12, value=amt)

            c_lbl.font = grand_total_font if is_grand else total_lbl_font
            c_val.font = grand_total_font if is_grand else data_font
            c_lbl.alignment = Alignment(horizontal="right", vertical="center")
            c_val.alignment = Alignment(horizontal="right", vertical="center")
            c_val.number_format = "₹#,##0.00"

            for col_i in (10, 11, 12):
                cell_s = ws.cell(row=curr_row, column=col_i)
                cell_s.border = grand_border if is_grand else cell_border
                if is_grand:
                    cell_s.fill = grand_total_fill
                else:
                    cell_s.fill = meta_lbl_fill
            merged_full_rows.add(curr_row)
            curr_row += 1

        # 5. Auto-fit column widths (ignoring full-width merged banners)
        min_widths = {1: 8, 2: 26, 3: 16, 4: 12, 5: 14, 6: 14, 7: 16, 8: 13, 9: 16, 10: 14, 11: 18, 12: 18}
        for col_idx in range(1, num_cols + 1):
            max_len = 0
            for row_idx in range(header_row, curr_row):
                if row_idx in merged_full_rows and col_idx < 10:
                    continue
                val = ws.cell(row=row_idx, column=col_idx).value
                if val is not None:
                    max_len = max(max_len, len(str(val)))
            col_letter = get_column_letter(col_idx)
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, min_widths.get(col_idx, 12)), 48)

        stream = io.BytesIO()
        wb.save(stream)
        return stream.getvalue()

    def generate_single_csv(
        self,
        tenant_id: int,
        purchase_order_id: int,
        user=None,
        po: Optional[PurchaseOrder] = None,
    ) -> bytes:
        from app.core.export_utils import build_csv_bytes
        from app.services.document_settings_service import DocumentSettingsService

        po = self._validate_exportable_po(tenant_id, purchase_order_id, user=user, po=po)
        store_id = po.store_id or (po.warehouse.store_id if getattr(po, "warehouse", None) else None)
        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        supplier_name = po.supplier.name if po.supplier else "N/A"
        destination = po.store.name if po.store else (po.warehouse.name if po.warehouse else "N/A")

        headers = [
            "S.No",
            "Product Name",
            "SKU",
            "Quantity",
            "Unit of Measure",
            "Unit Cost (INR)",
            "Tax Rate (%)",
            "Tax Amount (INR)",
            "Total Cost (INR)",
        ]
        rows = []
        for idx, item in enumerate(po.items, 1):
            p_name = item.product.name if item.product else f"Product #{item.product_id}"
            sku = (item.product.sku if item.product else "") or "-"
            unit_cost = self._to_decimal(item.unit_cost)
            tax_rate = self._to_decimal(item.tax_rate)
            tax_amt = self._to_decimal(item.tax_amount)
            total_cost = self._to_decimal(item.total_cost)
            rows.append([
                idx,
                p_name,
                sku,
                item.quantity,
                item.unit_of_measure or "pcs",
                f"{unit_cost:.2f}",
                f"{tax_rate:.2f}",
                f"{tax_amt:.2f}",
                f"{total_cost:.2f}",
            ])

        metadata = {
            "PO Number": po.order_number,
            "Supplier": supplier_name,
            "Destination": destination,
            "Status": (po.status or "draft").upper(),
            "Order Date": po.created_at.strftime("%Y-%m-%d %H:%M:%S") if po.created_at else "N/A",
            "Expected Delivery": po.expected_delivery_date.strftime("%Y-%m-%d") if po.expected_delivery_date else "N/A",
            "Invoice / DC Number": po.invoice_number or "N/A",
            "Subtotal (INR)": f"{self._to_decimal(po.subtotal):.2f}",
            "Tax Amount (INR)": f"{self._to_decimal(po.tax_amount):.2f}",
            "Discount (INR)": f"{self._to_decimal(po.discount_amount):.2f}",
            "Shipping Charges (INR)": f"{self._to_decimal(po.shipping_charges):.2f}",
            "Grand Total (INR)": f"{self._to_decimal(po.total_amount):.2f}",
        }
        return build_csv_bytes(
            headers=headers,
            rows=rows,
            branding=branding,
            title=f"PURCHASE ORDER - {po.order_number}",
            metadata=metadata,
        )
