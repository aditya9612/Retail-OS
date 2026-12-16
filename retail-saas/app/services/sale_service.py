from datetime import date, datetime
from decimal import Decimal
import html
from typing import Any, Dict, List, Optional, Union
from fastapi import HTTPException, status
from fastapi.responses import HTMLResponse, JSONResponse, Response
import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.core.tenant import get_request_store_id_ctx
from app.models.sale import Sale, SaleItem
from app.models.inventory import Inventory, StockMovement
from app.models.product import Product
from app.models.store import Store
from app.repositories.sale_repo import SaleRepository
from app.schemas.sale import SaleCreate, SaleUpdate, SaleResponse, SaleThermalMode, SaleSummaryResponse
from app.services.document_settings_service import DocumentSettingsService
from app.utils.constants import StockMovementType


class SaleService:

    @staticmethod
    def create_sale(
        db: Session,
        data: SaleCreate,
        current_user=None,
    ):
        if not data.items:
            raise ValueError("Sale must contain at least one item")

        effective_store_id = data.store_id
        if current_user and getattr(current_user, "tenant_id", None) is not None:
            if effective_store_id is None and get_request_store_id_ctx() is None and (
                is_tenant_wide_authorized(current_user, db) and getattr(current_user, "store_id", None) is None
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="store_id is required",
                )
            effective_store_id = resolve_authorized_store_id(
                db,
                current_user,
                effective_store_id,
                allow_tenant_default=False,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create sales for another store",
                not_found_msg=f"Store with id {effective_store_id} not found" if effective_store_id is not None else None,
            )
        elif effective_store_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="store_id is required",
            )
        data.store_id = effective_store_id

        store_exists = (
            db.query(Store)
            .filter(Store.id == data.store_id)
            .first()
        )

        if not store_exists:
            raise ValueError(f"Store with id {data.store_id} not found")

        if current_user and getattr(current_user, "tenant_id", None) is not None:
            if store_exists.tenant_id != current_user.tenant_id:
                raise ValueError("Store does not belong to the user's tenant")
            tenant_id = current_user.tenant_id
        else:
            if not store_exists.tenant_id:
                raise ValueError(f"Store with id {data.store_id} is not associated with any tenant")
            tenant_id = store_exists.tenant_id

        customer = None
        if data.customer_id is not None:
            from app.models.customer import Customer
            customer = (
                db.query(Customer)
                .filter(Customer.id == data.customer_id)
                .first()
            )
            if not customer:
                raise ValueError(f"Customer with id {data.customer_id} not found")
            if customer.tenant_id != tenant_id:
                raise ValueError("Customer does not belong to the user's tenant")

        subtotal = Decimal("0.00")
        total_discount = Decimal("0.00")
        tax_amount = Decimal("0.00")

        sale_items = []
        stock_movements = []

        try:
            for item in data.items:
                qty = item.stock if item.stock is not None else item.quantity
                if qty is None or qty <= 0:
                    raise ValueError(f"Quantity must be greater than 0 for product {item.product_id}")

                product = (
                    db.query(Product)
                    .filter(Product.id == item.product_id)
                    .first()
                )

                if not product:
                    raise ValueError(f"Product {item.product_id} not found")

                if product.tenant_id != tenant_id:
                    raise ValueError(f"Product {item.product_id} does not belong to the user's tenant")

                if not product.is_active:
                    raise ValueError(f"Product {item.product_id} is inactive")

                # Concurrency lock on inventory row
                inventory = (
                    db.query(Inventory)
                    .filter(
                        Inventory.store_id == data.store_id,
                        Inventory.product_id == item.product_id,
                        Inventory.tenant_id == tenant_id
                    )
                    .with_for_update()
                    .first()
                )

                if not inventory:
                    raise ValueError(
                        f"Product {item.product_id} is not available in this store inventory"
                    )

                if qty > inventory.quantity:
                    raise ValueError(
                        f"Insufficient stock for product {item.product_id}. Available stock: {inventory.quantity}"
                    )

                unit_price = Decimal(str(item.unit_price)) if (item.unit_price is not None and item.unit_price > 0) else Decimal(str(product.selling_price))
                item_gross = (unit_price * Decimal(str(qty))).quantize(Decimal("0.01"))
                item_discount = Decimal(str(item.discount or 0)).quantize(Decimal("0.01"))

                if item_discount < 0:
                    raise ValueError(f"Discount cannot be negative for product {item.product_id}")

                if item_discount > item_gross:
                    raise ValueError(f"Discount cannot exceed item value for product {item.product_id}")

                taxable_amount = item_gross - item_discount
                gst_rate = Decimal(str(product.gst_rate or 0))
                item_tax = (taxable_amount * gst_rate / Decimal("100")).quantize(Decimal("0.01"))
                item_total = taxable_amount + item_tax

                subtotal += taxable_amount
                total_discount += item_discount
                tax_amount += item_tax

                sale_item = SaleItem(
                    product_id=item.product_id,
                    quantity=qty,
                    unit_price=unit_price,
                    tax_rate=gst_rate,
                    tax_amount=item_tax,
                    total_price=item_total
                )
                sale_item.discount = item_discount
                sale_items.append(sale_item)

                # Track inventory decrement & stock movement audit
                prev_stock = inventory.quantity
                inventory.quantity -= qty
                new_stock = inventory.quantity

                movement = StockMovement(
                    tenant_id=tenant_id,
                    store_id=data.store_id,
                    product_id=item.product_id,
                    batch_id=inventory.batch_id,
                    movement_type=StockMovementType.STOCK_OUT.value,
                    quantity=Decimal(str(qty)),
                    previous_stock=prev_stock,
                    new_stock=new_stock,
                    reference_type="SALE",
                    notes="Sale line item deducted",
                    created_by=getattr(current_user, "id", None),
                )
                stock_movements.append(movement)

            sale_num = getattr(data, "sale_number", None) or getattr(data, "invoice_number", None)
            if sale_num:
                sale_num = str(sale_num).strip()
                existing = db.query(Sale).filter(Sale.sale_number == sale_num, Sale.tenant_id == tenant_id).first()
                if existing:
                    raise ValueError(f"Sale with number '{sale_num}' already exists")
            else:
                sale_num = f"INV-{data.store_id}-{datetime.utcnow().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"

            sale = Sale(
                tenant_id=tenant_id,
                store_id=data.store_id,
                sale_number=sale_num,
                subtotal=subtotal,
                tax_amount=tax_amount,
                total_amount=subtotal + tax_amount,
                payment_method=data.payment_method,
                payment_status=getattr(data, "payment_status", "paid") or "paid",
            )
            sale.customer_id = data.customer_id
            sale.discount = total_discount
            sale.items = sale_items

            if customer:
                customer.total_spend = (customer.total_spend or 0) + int(subtotal + tax_amount)

            db.add(sale)
            db.flush()

            for sm in stock_movements:
                sm.reference_id = sale.id
                sm.notes = f"Sale created: {sale.sale_number}"
                db.add(sm)

            db.commit()
            db.refresh(sale)
            return sale
        except Exception:
            db.rollback()
            raise

    @staticmethod
    def get_sales(
        db: Session,
        tenant_id: int,
        store_id: Optional[int] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        payment_method: Optional[str] = None,
        payment_status: Optional[str] = None,
        search: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        user=None,
    ):
        if user is not None:
            store_id = resolve_effective_store_id(
                db,
                user,
                store_id,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot access sales for another store",
                not_found_msg="Store not found",
            )
        elif store_id is not None:
            store = db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            if not store:
                return []
        return SaleRepository.get_all(
            db,
            tenant_id=tenant_id,
            store_id=store_id,
            start_date=start_date,
            end_date=end_date,
            payment_method=payment_method,
            payment_status=payment_status,
            search=search,
            page=page,
            page_size=page_size,
        )

    @staticmethod
    def get_sale(
        db: Session,
        sale_id: int,
        tenant_id: int,
        user=None,
    ):
        sale = SaleRepository.get_by_id(db, sale_id=sale_id, tenant_id=tenant_id)
        if not sale:
            raise ValueError(f"Sale with id {sale_id} not found")

        if user is not None:
            enforce_single_store_access(
                db,
                user,
                sale.store_id,
                cross_store_msg="Access denied: cannot access sales for another store",
                not_found_msg=f"Sale with id {sale_id} not found",
            )

        return sale

    @staticmethod
    def update_sale(
        db: Session,
        sale_id: int,
        data: Union[SaleCreate, SaleUpdate],
        tenant_id: int,
        user=None,
    ):
        sale = SaleRepository.get_by_id(db, sale_id=sale_id, tenant_id=tenant_id)
        if not sale:
            raise ValueError(f"Sale with id {sale_id} not found")

        if sale.payment_status in ("cancelled", "voided"):
            raise ValueError(f"Cannot update a {sale.payment_status} sale")

        if user is not None:
            enforce_single_store_access(
                db,
                user,
                sale.store_id,
                cross_store_msg="Access denied: cannot update sales for another store",
                not_found_msg=f"Sale with id {sale_id} not found",
            )

        target_store_id = sale.store_id
        if getattr(data, "store_id", None) is not None:
            store_exists = db.query(Store).filter(Store.id == data.store_id).first()
            if not store_exists:
                raise ValueError(f"Store with id {data.store_id} not found")
            if store_exists.tenant_id != tenant_id:
                raise ValueError("Store does not belong to the user's tenant")
            if user is not None:
                target_store_id = resolve_authorized_store_id(
                    db,
                    user,
                    data.store_id,
                    allow_tenant_default=False,
                    missing_store_msg="Access denied: user has no assigned store",
                    cross_store_msg="Access denied: cannot move sale to another store",
                    not_found_msg="Store not found",
                )
            else:
                target_store_id = data.store_id

        if getattr(data, "customer_id", None) is not None:
            from app.models.customer import Customer
            customer = db.query(Customer).filter(Customer.id == data.customer_id).first()
            if not customer:
                raise ValueError(f"Customer with id {data.customer_id} not found")
            if customer.tenant_id != tenant_id:
                raise ValueError("Customer does not belong to the user's tenant")

        try:
            # Update sale_number if provided (supports invoice_number alias and preserves synchronization)
            raw_sale_num = getattr(data, "sale_number", None)
            raw_inv_num = getattr(data, "invoice_number", None)

            new_sale_num = None
            if raw_sale_num is not None and str(raw_sale_num).strip() != sale.sale_number:
                new_sale_num = str(raw_sale_num).strip()
            elif raw_inv_num is not None and str(raw_inv_num).strip() != sale.sale_number:
                new_sale_num = str(raw_inv_num).strip()
            elif raw_sale_num is not None:
                new_sale_num = str(raw_sale_num).strip()
            elif raw_inv_num is not None:
                new_sale_num = str(raw_inv_num).strip()

            if new_sale_num is not None:
                if not new_sale_num:
                    raise ValueError("Sale number cannot be empty or whitespace only.")
                if new_sale_num != sale.sale_number:
                    existing = (
                        db.query(Sale)
                        .filter(
                            Sale.tenant_id == tenant_id,
                            Sale.sale_number == new_sale_num,
                            Sale.id != sale.id,
                        )
                        .first()
                    )
                    if existing:
                        raise ValueError(f"Sale with number '{new_sale_num}' already exists")
                    sale.sale_number = new_sale_num

            if getattr(data, "items", None) is not None:
                if not data.items:
                    raise ValueError("Sale must contain at least one item")

                # Restore previous inventory with concurrency lock
                for old_item in sale.items:
                    old_inventory = (
                        db.query(Inventory)
                        .filter(
                            Inventory.store_id == sale.store_id,
                            Inventory.product_id == old_item.product_id,
                            Inventory.tenant_id == tenant_id
                        )
                        .with_for_update()
                        .first()
                    )
                    if old_inventory:
                        prev_q = old_inventory.quantity
                        old_inventory.quantity += old_item.quantity
                        sm_restore = StockMovement(
                            tenant_id=tenant_id,
                            store_id=sale.store_id,
                            product_id=old_item.product_id,
                            batch_id=old_inventory.batch_id,
                            movement_type=StockMovementType.ADJUSTMENT.value,
                            quantity=Decimal(str(old_item.quantity)),
                            previous_stock=prev_q,
                            new_stock=old_inventory.quantity,
                            reference_id=sale.id,
                            reference_type="SALE_UPDATE_RESTORE",
                            notes=f"Sale updated (restored previous items): {sale.sale_number}",
                            created_by=getattr(user, "id", None),
                        )
                        db.add(sm_restore)

                sale.items.clear()

                subtotal = Decimal("0.00")
                total_discount = Decimal("0.00")
                tax_amount = Decimal("0.00")

                for item in data.items:
                    qty = item.stock if item.stock is not None else item.quantity
                    if qty is None or qty <= 0:
                        raise ValueError(f"Quantity must be greater than 0 for product {item.product_id}")

                    product = db.query(Product).filter(Product.id == item.product_id).first()
                    if not product:
                        raise ValueError(f"Product {item.product_id} not found")
                    if product.tenant_id != tenant_id:
                        raise ValueError(f"Product {item.product_id} does not belong to the user's tenant")

                    if not product.is_active:
                        raise ValueError(f"Product {item.product_id} is inactive")

                    inventory = (
                        db.query(Inventory)
                        .filter(
                            Inventory.store_id == target_store_id,
                            Inventory.product_id == item.product_id,
                            Inventory.tenant_id == tenant_id
                        )
                        .with_for_update()
                        .first()
                    )

                    if not inventory:
                        raise ValueError(f"Product {item.product_id} is not available in this store inventory")

                    if qty > inventory.quantity:
                        raise ValueError(
                            f"Insufficient stock for product {item.product_id}. Available stock: {inventory.quantity}"
                        )

                    unit_price = Decimal(str(item.unit_price)) if (item.unit_price is not None and item.unit_price > 0) else Decimal(str(product.selling_price))
                    item_gross = (unit_price * Decimal(str(qty))).quantize(Decimal("0.01"))
                    item_discount = Decimal(str(item.discount or 0)).quantize(Decimal("0.01"))

                    if item_discount < 0:
                        raise ValueError(f"Discount cannot be negative for product {item.product_id}")

                    if item_discount > item_gross:
                        raise ValueError(f"Discount cannot exceed item value for product {item.product_id}")

                    taxable_amount = item_gross - item_discount
                    gst_rate = Decimal(str(product.gst_rate or 0))
                    item_tax = (taxable_amount * gst_rate / Decimal("100")).quantize(Decimal("0.01"))
                    item_total = taxable_amount + item_tax

                    subtotal += taxable_amount
                    total_discount += item_discount
                    tax_amount += item_tax

                    sale_item = SaleItem(
                        product_id=item.product_id,
                        quantity=qty,
                        unit_price=unit_price,
                        tax_rate=gst_rate,
                        tax_amount=item_tax,
                        total_price=item_total
                    )
                    sale_item.discount = item_discount
                    sale.items.append(sale_item)

                    prev_q = inventory.quantity
                    inventory.quantity -= qty
                    sm_deduct = StockMovement(
                        tenant_id=tenant_id,
                        store_id=target_store_id,
                        product_id=item.product_id,
                        batch_id=inventory.batch_id,
                        movement_type=StockMovementType.STOCK_OUT.value,
                        quantity=Decimal(str(qty)),
                        previous_stock=prev_q,
                        new_stock=inventory.quantity,
                        reference_id=sale.id,
                        reference_type="SALE_UPDATE_DEDUCT",
                        notes=f"Sale updated (deducted new items): {sale.sale_number}",
                        created_by=getattr(user, "id", None),
                    )
                    db.add(sm_deduct)

                sale.subtotal = subtotal
                sale.tax_amount = tax_amount
                sale.total_amount = subtotal + tax_amount

            if target_store_id != sale.store_id and getattr(data, "items", None) is None:
                # Reallocate stock for existing sale items when moving store without changing items
                for existing_item in sale.items:
                    old_inventory = (
                        db.query(Inventory)
                        .filter(
                            Inventory.store_id == sale.store_id,
                            Inventory.product_id == existing_item.product_id,
                            Inventory.tenant_id == tenant_id,
                        )
                        .with_for_update()
                        .first()
                    )
                    if old_inventory:
                        prev_old = old_inventory.quantity
                        old_inventory.quantity += existing_item.quantity
                        db.add(
                            StockMovement(
                                tenant_id=tenant_id,
                                store_id=sale.store_id,
                                product_id=existing_item.product_id,
                                batch_id=old_inventory.batch_id,
                                movement_type=StockMovementType.ADJUSTMENT.value,
                                quantity=Decimal(str(existing_item.quantity)),
                                previous_stock=prev_old,
                                new_stock=old_inventory.quantity,
                                reference_id=sale.id,
                                reference_type="SALE_STORE_MOVE_RESTORE",
                                notes=f"Sale moved to store {target_store_id}: {sale.sale_number}",
                                created_by=getattr(user, "id", None),
                            )
                        )
                    new_inventory = (
                        db.query(Inventory)
                        .filter(
                            Inventory.store_id == target_store_id,
                            Inventory.product_id == existing_item.product_id,
                            Inventory.tenant_id == tenant_id,
                        )
                        .with_for_update()
                        .first()
                    )
                    if not new_inventory:
                        raise ValueError(
                            f"No inventory found in store {target_store_id} for product {existing_item.product_id}"
                        )
                    if new_inventory.quantity < existing_item.quantity:
                        raise ValueError(
                            f"Insufficient stock in store {target_store_id} for product {existing_item.product_id}. "
                            f"Available: {new_inventory.quantity}, Required: {existing_item.quantity}"
                        )
                    prev_new = new_inventory.quantity
                    new_inventory.quantity -= existing_item.quantity
                    db.add(
                        StockMovement(
                            tenant_id=tenant_id,
                            store_id=target_store_id,
                            product_id=existing_item.product_id,
                            batch_id=new_inventory.batch_id,
                            movement_type=StockMovementType.STOCK_OUT.value,
                            quantity=Decimal(str(existing_item.quantity)),
                            previous_stock=prev_new,
                            new_stock=new_inventory.quantity,
                            reference_id=sale.id,
                            reference_type="SALE_STORE_MOVE_DEDUCT",
                            notes=f"Sale moved from store {sale.store_id}: {sale.sale_number}",
                            created_by=getattr(user, "id", None),
                        )
                    )

            if target_store_id != sale.store_id:
                sale.store_id = target_store_id
            if getattr(data, "customer_id", None) is not None:
                sale.customer_id = data.customer_id
            if getattr(data, "payment_method", None):
                sale.payment_method = data.payment_method
            if getattr(data, "payment_status", None):
                sale.payment_status = data.payment_status
            elif getattr(data, "status", None):
                sale.payment_status = data.status
            sale.updated_at = datetime.utcnow()

            return SaleRepository.update(db, sale)
        except Exception:
            db.rollback()
            raise

    @staticmethod
    def void_sale(
        db: Session,
        sale_id: int,
        tenant_id: int,
        reason: str = "Cancelled by cashier",
        user=None,
    ):
        sale = SaleRepository.get_by_id(db, sale_id=sale_id, tenant_id=tenant_id)
        if not sale:
            raise ValueError(f"Sale with id {sale_id} not found")

        if sale.payment_status in ("cancelled", "voided"):
            raise ValueError(f"Sale {sale_id} is already cancelled")

        if user is not None:
            enforce_single_store_access(
                db,
                user,
                sale.store_id,
                cross_store_msg="Access denied: cannot void sales for another store",
                not_found_msg=f"Sale with id {sale_id} not found",
            )

        try:
            for item in sale.items:
                inventory = (
                    db.query(Inventory)
                    .filter(
                        Inventory.store_id == sale.store_id,
                        Inventory.product_id == item.product_id,
                        Inventory.tenant_id == tenant_id
                    )
                    .with_for_update()
                    .first()
                )
                if inventory:
                    prev_stock = inventory.quantity
                    inventory.quantity += item.quantity
                    new_stock = inventory.quantity
                else:
                    prev_stock = Decimal("0.0000")
                    inventory = Inventory(
                        tenant_id=tenant_id,
                        store_id=sale.store_id,
                        product_id=item.product_id,
                        quantity=Decimal(str(item.quantity)),
                    )
                    new_stock = Decimal(str(item.quantity))
                    db.add(inventory)
                    db.flush()

                movement = StockMovement(
                    tenant_id=tenant_id,
                    store_id=sale.store_id,
                    product_id=item.product_id,
                    batch_id=getattr(inventory, "batch_id", None),
                    movement_type=StockMovementType.RETURN.value,
                    quantity=Decimal(str(item.quantity)),
                    previous_stock=prev_stock,
                    new_stock=new_stock,
                    reference_id=sale.id,
                    reference_type="SALE_VOID",
                    notes=f"Sale voided: {reason}",
                    created_by=getattr(user, "id", None),
                )
                db.add(movement)

            if getattr(sale, "customer_id", None) is not None:
                from app.models.customer import Customer
                customer = db.query(Customer).filter(Customer.id == sale.customer_id).first()
                if customer and customer.total_spend:
                    customer.total_spend = max(0, customer.total_spend - int(sale.total_amount))

            sale.payment_status = "cancelled"
            sale.updated_at = datetime.utcnow()

            db.commit()
            db.refresh(sale)
            return sale
        except Exception:
            db.rollback()
            raise

    @staticmethod
    def delete_sale(
        db: Session,
        sale_id: int,
        tenant_id: int,
        user=None,
    ):
        sale = SaleRepository.get_by_id(db, sale_id=sale_id, tenant_id=tenant_id)
        if not sale:
            raise ValueError(f"Sale with id {sale_id} not found")

        if user is not None:
            enforce_single_store_access(
                db,
                user,
                sale.store_id,
                cross_store_msg="Access denied: cannot delete sales for another store",
                not_found_msg=f"Sale with id {sale_id} not found",
            )

        try:
            if sale.payment_status not in ("cancelled", "voided"):
                for item in sale.items:
                    inventory = (
                        db.query(Inventory)
                        .filter(
                            Inventory.store_id == sale.store_id,
                            Inventory.product_id == item.product_id,
                            Inventory.tenant_id == tenant_id
                        )
                        .with_for_update()
                        .first()
                    )
                    if inventory:
                        prev_stock = inventory.quantity
                        inventory.quantity += item.quantity
                        new_stock = inventory.quantity
                    else:
                        prev_stock = Decimal("0.0000")
                        inventory = Inventory(
                            tenant_id=tenant_id,
                            store_id=sale.store_id,
                            product_id=item.product_id,
                            quantity=Decimal(str(item.quantity)),
                        )
                        new_stock = Decimal(str(item.quantity))
                        db.add(inventory)
                        db.flush()

                    movement = StockMovement(
                        tenant_id=tenant_id,
                        store_id=sale.store_id,
                        product_id=item.product_id,
                        batch_id=getattr(inventory, "batch_id", None),
                        movement_type=StockMovementType.RETURN.value,
                        quantity=Decimal(str(item.quantity)),
                        previous_stock=prev_stock,
                        new_stock=new_stock,
                        reference_id=sale.id,
                        reference_type="SALE_DELETE",
                        notes="Sale deleted from system; inventory restored",
                        created_by=getattr(user, "id", None),
                    )
                    db.add(movement)

                if getattr(sale, "customer_id", None) is not None:
                    from app.models.customer import Customer
                    customer = db.query(Customer).filter(Customer.id == sale.customer_id).first()
                    if customer and customer.total_spend:
                        customer.total_spend = max(0, customer.total_spend - int(sale.total_amount))

            SaleRepository.delete(db, sale)

            return {
                "message": "Sale deleted successfully",
                "sale_id": sale_id
            }
        except Exception:
            db.rollback()
            raise

    @staticmethod
    def get_summary(
        db: Session,
        tenant_id: int,
        store_id: Optional[int] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        user=None,
    ):
        if user is not None:
            store_id = resolve_effective_store_id(
                db,
                user,
                store_id,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot access sales summary for another store",
                not_found_msg="Store not found",
            )

        return SaleRepository.get_summary(
            db,
            tenant_id=tenant_id,
            store_id=store_id,
            start_date=start_date,
            end_date=end_date,
        )

    @staticmethod
    def get_sale_receipt_data(
        db: Session,
        sale_id: int,
        tenant_id: int,
        user: Optional[Any] = None,
        base_url: Optional[str] = None,
    ) -> dict:
        from urllib.parse import urlencode
        from app.models.customer import Customer
        from app.models.user import User
        from app.utils.thermal_printer import render_thermal_text_from_ctx, resolve_paper_width

        sale = SaleService.get_sale(db, sale_id, tenant_id=tenant_id, user=user)
        store = db.query(Store).filter(Store.id == sale.store_id, Store.tenant_id == tenant_id).first()
        branding = DocumentSettingsService(db).resolve_branding(
            tenant_id=tenant_id,
            store_id=sale.store_id,
        )
        store_name = branding.business_name or (store.name if store else "Retail Store")
        branch_name = branding.branch_name or (store.name if store else "")
        store_address = branding.address or (
            f"{store.city or ''}, {store.state or ''} {store.pincode or ''}".strip(", ") if store else None
        )
        store_phone = branding.phone or (store.phone if store else None)
        gstin = branding.gstin if branding.show_gstin else None
        footer_text = branding.footer_text or f"Thank you for shopping with {store_name}."

        customer_name = getattr(sale, "customer_name", None)
        customer_phone = getattr(sale, "customer_phone", None)
        cust_id = getattr(sale, "customer_id", None)
        if cust_id and (not customer_name or not customer_phone):
            cust = db.query(Customer).filter(Customer.id == cust_id).first()
            if cust:
                customer_name = customer_name or cust.name
                customer_phone = customer_phone or cust.phone

        cashier_id = getattr(sale, "user_id", None) or getattr(sale, "cashier_id", None)
        cashier = db.query(User).filter(User.id == cashier_id).first() if cashier_id else user
        cashier_name = (
            cashier.full_name.strip()
            if cashier and getattr(cashier, "full_name", None) and cashier.full_name.strip()
            else (cashier.email if cashier and getattr(cashier, "email", None) else None)
        )

        items_data = []
        mrp_savings_total = Decimal("0.00")
        for it in (sale.items or []):
            prod = db.query(Product).filter(Product.id == it.product_id).first()
            p_name = prod.name if prod else f"Product #{it.product_id}"
            u_price = Decimal(str(it.unit_price or 0))
            qty_d = Decimal(str(it.quantity or 1))
            mrp_val = Decimal(str(prod.mrp)) if (prod and getattr(prod, "mrp", None) is not None) else u_price
            if mrp_val < u_price:
                mrp_val = u_price
            mrp_savings_total += max(Decimal("0.00"), (mrp_val - u_price) * qty_d)
            line_tot = (
                Decimal(str(it.total_price))
                if getattr(it, "total_price", None) is not None
                else (u_price * qty_d)
            )
            it_gst_rate = getattr(it, "tax_rate", None)
            if it_gst_rate is None and prod is not None:
                it_gst_rate = getattr(prod, "tax_rate", None)
            items_data.append({
                "name": p_name,
                "quantity": it.quantity,
                "gst_rate": it_gst_rate if it_gst_rate is not None else Decimal("0.00"),
                "gst_amount": Decimal(str(getattr(it, "tax_amount", 0) or 0)),
                "mrp": mrp_val,
                "unit_price": u_price,
                "line_amount": (u_price * qty_d).quantize(Decimal("0.01")),
                "total_amount": line_tot,
            })

        discount_amt = Decimal(str(getattr(sale, "discount_amount", None) or 0)).quantize(Decimal("0.01"))
        tax_amt = Decimal(str(getattr(sale, "tax_amount", None) or 0)).quantize(Decimal("0.01"))
        cgst_amt = (tax_amt / Decimal("2")).quantize(Decimal("0.01")) if tax_amt > 0 else Decimal("0.00")
        sgst_amt = (tax_amt - cgst_amt).quantize(Decimal("0.01")) if tax_amt > 0 else Decimal("0.00")
        total_mrp_savings = (mrp_savings_total + discount_amt).quantize(Decimal("0.01"))

        sale_num = sale.sale_number or f"SALE-{sale.id}"
        eff_pw = resolve_paper_width(None, branding.document_template)

        qr_data = None
        if branding.show_qr:
            pay_st = str(getattr(sale, "payment_status", "") or "").lower().strip()
            total_dec = Decimal(str(sale.total_amount or 0))
            if branding.upi_id and total_dec > Decimal("0.00") and pay_st in ("unpaid", "partial", "pending", ""):
                payee = str(branding.upi_payee_name or store_name).strip()
                qr_data = "upi://pay?" + urlencode({
                    "pa": branding.upi_id,
                    "pn": payee[:50],
                    "am": f"{total_dec:.2f}",
                    "cu": "INR",
                    "tn": f"Sale {sale_num}"[:40],
                })
            else:
                qr_data = (
                    f"{base_url.rstrip('/')}/api/v1/sales/{sale.id}/thermal?mode=html"
                    if base_url
                    else f"SALE:{sale_num}|TOTAL:{total_dec:.2f}"
                )

        pay_st_u = str(getattr(sale, "payment_status", "") or "PAID").upper()
        paid_amt = Decimal(str(sale.total_amount or 0)) if pay_st_u == "PAID" else Decimal("0.00")

        ctx_dict = {
            "sale_id": sale.id,
            "sale_number": sale_num,
            "order_number": sale_num,
            "doc_number_label": "Bill No",
            "doc_title": "TAX INVOICE / SALES RECEIPT" if (gstin or tax_amt > 0) else "CASH MEMO / SALES RECEIPT",
            "document_template": branding.document_template,
            "paper_width": eff_pw,
            "store_name": store_name,
            "branch_name": branch_name,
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
            "items": items_data,
            "subtotal": Decimal(str(sale.subtotal)),
            "discount_amount": discount_amt,
            "total_mrp_savings": total_mrp_savings,
            "cgst_amount": cgst_amt,
            "sgst_amount": sgst_amt,
            "igst_amount": Decimal("0.00"),
            "tax_amount": tax_amt,
            "round_off": Decimal("0.00"),
            "total_amount": Decimal(str(sale.total_amount)),
            "payment_status": sale.payment_status,
            "payment_method": sale.payment_method,
            "payment_modes": [sale.payment_method] if sale.payment_method else ["CASH"],
            "paid_amount": paid_amt,
            "created_at": sale.created_at,
            "sale_model": sale,
        }
        ctx_dict["formatted_receipt"] = render_thermal_text_from_ctx(ctx_dict, paper_width=eff_pw) + "\n\n\n\x1b\x69"
        return ctx_dict

    @staticmethod
    def _generate_sale_thermal_image(ctx: dict) -> bytes:
        from app.utils.thermal_printer import render_thermal_png
        return render_thermal_png(ctx, paper_width=ctx.get("paper_width"))

    @staticmethod
    def _generate_sale_thermal_html(ctx: dict, auto_print: bool = False) -> str:
        from app.utils.thermal_printer import render_thermal_html
        return render_thermal_html(ctx, auto_print=auto_print, paper_width=ctx.get("paper_width"))

    @staticmethod
    def _generate_sale_thermal_pdf(ctx: dict) -> bytes:
        import io
        from PIL import Image
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas

        img_bytes = SaleService._generate_sale_thermal_image(ctx)
        pil_img = Image.open(io.BytesIO(img_bytes))
        img_w, img_h = pil_img.size

        # 80mm roll in points: 80 / 25.4 * 72 = 226.77 points
        page_width = 80.0 / 25.4 * 72.0
        page_height = page_width * (img_h / img_w)

        pdf_buf = io.BytesIO()
        c = canvas.Canvas(pdf_buf, pagesize=(page_width, page_height))
        c.drawImage(ImageReader(io.BytesIO(img_bytes)), 0, 0, width=page_width, height=page_height)
        c.showPage()
        c.save()
        return pdf_buf.getvalue()

    @staticmethod
    def export_sale_thermal(
        db: Session,
        sale_id: int,
        tenant_id: int,
        mode: Any = "preview",
        user: Optional[Any] = None,
        base_url: Optional[str] = None,
    ) -> Response:
        data = SaleService.get_sale_receipt_data(db, sale_id, tenant_id=tenant_id, user=user, base_url=base_url)
        mode_val = str(getattr(mode, "value", mode) or "preview").lower().strip()
        sale_num = data.get("sale_number", f"SALE-{sale_id}")

        # 1. Preview mode (Default) -> Visual 80mm receipt PNG rendered directly in Swagger UI
        if mode_val == SaleThermalMode.preview.value:
            img_bytes = SaleService._generate_sale_thermal_image(data)
            return Response(
                content=img_bytes,
                media_type="image/png",
                headers={
                    "Content-Disposition": f"inline; filename=sale_{sale_num}_thermal.png",
                    "X-Sale-Print-Type": "80mm-PNG-Preview",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        # 2. View mode -> Inline styled HTML page with auto-print dialog
        if mode_val == SaleThermalMode.view.value:
            html_content = SaleService._generate_sale_thermal_html(data, auto_print=True)
            return HTMLResponse(
                content=html_content,
                status_code=200,
                headers={"Content-Disposition": f"inline; filename=sale_{sale_num}_thermal.html"},
            )

        # 3. Download mode -> ESC/POS text file attachment download
        if mode_val == SaleThermalMode.download.value:
            text_payload = data["formatted_receipt"]
            return Response(
                content=text_payload.encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f"attachment; filename=sale_{sale_num}_thermal.txt",
                    "X-Sale-Print-Type": "ESC/POS",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        # 4. PDF mode -> 80mm Thermal Receipt PDF download
        if mode_val == SaleThermalMode.pdf.value:
            pdf_bytes = SaleService._generate_sale_thermal_pdf(data)
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f"attachment; filename=sale_{sale_num}_thermal.pdf",
                    "X-Sale-Print-Type": "80mm-PDF",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        # 5. HTML mode -> Styled raw HTML layout
        if mode_val == SaleThermalMode.html.value:
            html_content = SaleService._generate_sale_thermal_html(data, auto_print=False)
            return HTMLResponse(
                content=html_content,
                status_code=200,
                headers={"Content-Disposition": f"inline; filename=sale_{sale_num}_thermal.html"},
            )

        # 6. JSON mode -> Structured JSON payload
        if mode_val == SaleThermalMode.json.value:
            return JSONResponse(content=SaleResponse.model_validate(data["sale_model"]).model_dump(mode="json"))

        # 7. Text mode -> Raw ESC/POS text stream
        if mode_val == SaleThermalMode.text.value:
            return Response(
                content=data["formatted_receipt"].encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f"inline; filename=sale_{sale_num}_thermal.txt",
                    "X-Sale-Print-Type": "ESC/POS",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        raise ValueError(f"Unsupported delivery mode: '{mode_val}'")
