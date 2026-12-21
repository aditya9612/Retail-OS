from datetime import datetime
from decimal import Decimal
from typing import Any, Optional, Union
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, selectinload

from app.core.exceptions import AppException, ConflictException, NotFoundException
from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.product import Product
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.models.supplier import Supplier
from app.schemas.purchase_order import PurchaseOrderResponse
from app.schemas.supplier import (
    SupplierCreate,
    SupplierEmptyResponse,
    SupplierPurchaseHistoryResponse,
    SupplierResponse,
    SupplierUpdate,
)


class SupplierService:

    def __init__(self, db: Session):
        self.db = db

    def create_supplier(
        self,
        tenant_id: int,
        data: SupplierCreate,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Supplier:
        requested_store_id = store_id if store_id is not None else getattr(data, "store_id", None)
        if user is not None:
            effective_store_id = resolve_authorized_store_id(
                self.db,
                user,
                requested_store_id,
                allow_tenant_default=False,
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create supplier for another store",
            )
        else:
            effective_store_id = requested_store_id
        # Check duplicate supplier name within tenant
        existing_name = (
            self.db.query(Supplier)
            .filter(
                Supplier.tenant_id == tenant_id,
                func.lower(Supplier.name) == data.name.strip().lower(),
            )
            .first()
        )
        if existing_name:
            raise ConflictException(f"Supplier with name '{data.name.strip()}' already exists")

        # Check duplicate GSTIN within tenant if provided
        if data.gstin:
            existing_gstin = (
                self.db.query(Supplier)
                .filter(
                    Supplier.tenant_id == tenant_id,
                    func.upper(Supplier.gstin) == data.gstin.strip().upper(),
                )
                .first()
            )
            if existing_gstin:
                raise ConflictException(f"Supplier with GSTIN '{data.gstin.strip().upper()}' already exists")

        # Check duplicate phone within tenant if provided
        if data.phone and data.phone.strip():
            clean_phone = data.phone.strip()
            existing_phone = (
                self.db.query(Supplier)
                .filter(
                    Supplier.tenant_id == tenant_id,
                    Supplier.phone == clean_phone,
                )
                .first()
            )
            if existing_phone:
                raise ConflictException(f"Supplier with phone '{clean_phone}' already exists ({existing_phone.name})")

        supplier = Supplier(
            tenant_id=tenant_id,
            store_id=effective_store_id,
            name=data.name,
            contact_person=data.contact_person,
            email=str(data.email) if data.email else None,
            phone=data.phone,
            address=data.address,
            gstin=data.gstin,
            is_active=True,
        )

        try:
            self.db.add(supplier)
            self.db.commit()
            self.db.refresh(supplier)

        except Exception:
            self.db.rollback()
            raise

        return supplier

    def _store_supplier_filter(self, tenant_id: int, store_id: int):
        po_supplier_subq = (
            self.db.query(PurchaseOrder.supplier_id)
            .filter(
                PurchaseOrder.tenant_id == tenant_id,
                PurchaseOrder.store_id == store_id,
                PurchaseOrder.supplier_id.isnot(None),
            )
        )
        return or_(
            Supplier.store_id == store_id,
            Supplier.id.in_(po_supplier_subq),
        )

    def _apply_supplier_store_scope(
        self,
        query,
        tenant_id: int,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ):
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view suppliers for another store",
            )
            if user is not None
            else store_id
        )
        if effective_store_id is not None:
            query = query.filter(self._store_supplier_filter(tenant_id, effective_store_id))
        return query, effective_store_id

    def list_suppliers(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ) -> Union[list[SupplierResponse], SupplierEmptyResponse]:

        query = self.db.query(Supplier).filter(
            Supplier.tenant_id == tenant_id
        )
        query, _ = self._apply_supplier_store_scope(query, tenant_id, store_id=store_id, user=user)

        if is_active is not None:
            query = query.filter(Supplier.is_active == is_active)

        if search:
            clean_search = search.strip()
            if clean_search:
                term = f"%{clean_search}%"
                query = query.filter(
                    or_(
                        Supplier.name.ilike(term),
                        Supplier.phone.ilike(term),
                        Supplier.contact_person.ilike(term),
                        Supplier.gstin.ilike(term),
                    )
                )

        query = query.order_by(Supplier.created_at.desc())

        if page is not None and page_size is not None:
            offset = (page - 1) * page_size
            query = query.offset(offset).limit(page_size)

        suppliers = query.all()

        if not suppliers:
            return SupplierEmptyResponse(
                success=True,
                message="No suppliers found",
                data=[],
            )

        return [SupplierResponse.model_validate(s) for s in suppliers]

    def list_suppliers_with_counts(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ) -> dict:
        from app.utils.pagination import count_boolean_flag, paginate_query

        base_query = self.db.query(Supplier).filter(Supplier.tenant_id == tenant_id)
        base_query, effective_store_id = self._apply_supplier_store_scope(
            base_query, tenant_id, store_id=store_id, user=user
        )
        query = base_query
        if is_active is not None:
            query = query.filter(Supplier.is_active == is_active)
        if search:
            clean_search = search.strip()
            if clean_search:
                term = f"%{clean_search}%"
                query = query.filter(
                    or_(
                        Supplier.name.ilike(term),
                        Supplier.phone.ilike(term),
                        Supplier.contact_person.ilike(term),
                        Supplier.gstin.ilike(term),
                    )
                )
        query = query.order_by(Supplier.created_at.desc())
        suppliers, total, eff_page, eff_size, total_pages = paginate_query(
            query, page=page, page_size=page_size
        )
        if effective_store_id is not None:
            total_c = base_query.count()
            active_c = base_query.filter(Supplier.is_active.is_(True)).count()
            counts = {"total": total_c, "active": active_c, "inactive": total_c - active_c}
        else:
            counts = count_boolean_flag(self.db, Supplier, tenant_id, Supplier.is_active)
        return {
            "success": True,
            "message": "Suppliers retrieved successfully" if suppliers else "No suppliers found",
            "items": [SupplierResponse.model_validate(s) for s in suppliers],
            "total": total,
            "page": eff_page,
            "page_size": eff_size,
            "total_pages": total_pages,
            "counts": counts,
        }

    def get_supplier(
        self,
        tenant_id: int,
        supplier_id: int,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Supplier:

        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view supplier for another store",
            )
            if user is not None
            else store_id
        )

        supplier = (
            self.db.query(Supplier)
            .filter(
                Supplier.id == supplier_id,
                Supplier.tenant_id == tenant_id,
            )
            .first()
        )

        if not supplier:
            raise NotFoundException(
                "Supplier not found"
            )

        if effective_store_id is not None and supplier.store_id != effective_store_id:
            has_store_po = (
                self.db.query(PurchaseOrder.id)
                .filter(
                    PurchaseOrder.tenant_id == tenant_id,
                    PurchaseOrder.supplier_id == supplier_id,
                    PurchaseOrder.store_id == effective_store_id,
                )
                .first()
                is not None
            )
            if not has_store_po:
                if supplier.store_id is not None:
                    if user is not None:
                        enforce_single_store_access(
                            self.db,
                            user,
                            supplier.store_id,
                            active_store_id=store_id,
                            cross_store_msg="Access denied: supplier belongs to another store",
                            not_found_msg="Supplier not found",
                        )
                    else:
                        raise NotFoundException("Supplier not found")
                other_po = (
                    self.db.query(PurchaseOrder.store_id)
                    .filter(
                        PurchaseOrder.tenant_id == tenant_id,
                        PurchaseOrder.supplier_id == supplier_id,
                        PurchaseOrder.store_id.isnot(None),
                    )
                    .first()
                )
                if other_po is not None:
                    if user is not None:
                        enforce_single_store_access(
                            self.db,
                            user,
                            other_po[0],
                            active_store_id=store_id,
                            cross_store_msg="Access denied: supplier belongs to another store",
                            not_found_msg="Supplier not found",
                        )
                    else:
                        raise NotFoundException("Supplier not found")

        return supplier

    def update_supplier(
        self,
        tenant_id: int,
        supplier_id: int,
        data: SupplierUpdate,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Supplier:

        supplier = self.get_supplier(
            tenant_id,
            supplier_id,
            user=user,
            store_id=store_id,
        )

        update_data = data.model_dump(
            exclude_unset=True
        )

        if "store_id" in update_data:
            new_store_id = update_data["store_id"]
            if user is not None:
                if new_store_id is not None:
                    update_data["store_id"] = resolve_authorized_store_id(
                        self.db,
                        user,
                        new_store_id,
                        allow_tenant_default=False,
                        missing_store_msg="Access denied: user has no assigned store",
                        cross_store_msg="Access denied: cannot move supplier to another store",
                    )
                elif not is_tenant_wide_authorized(user, self.db):
                    raise AppException("Access denied: cannot unassign store from supplier", status_code=403)

        if "name" in update_data and update_data["name"] is not None:
            existing_name = (
                self.db.query(Supplier)
                .filter(
                    Supplier.tenant_id == tenant_id,
                    func.lower(Supplier.name) == update_data["name"].strip().lower(),
                    Supplier.id != supplier_id,
                )
                .first()
            )
            if existing_name:
                raise ConflictException(f"Supplier with name '{update_data['name'].strip()}' already exists")

        if "gstin" in update_data and update_data["gstin"] is not None:
            existing_gstin = (
                self.db.query(Supplier)
                .filter(
                    Supplier.tenant_id == tenant_id,
                    func.upper(Supplier.gstin) == update_data["gstin"].strip().upper(),
                    Supplier.id != supplier_id,
                )
                .first()
            )
            if existing_gstin:
                raise ConflictException(f"Supplier with GSTIN '{update_data['gstin'].strip().upper()}' already exists")

        if "phone" in update_data and update_data["phone"] is not None:
            clean_phone = str(update_data["phone"]).strip()
            if clean_phone:
                existing_phone = (
                    self.db.query(Supplier)
                    .filter(
                        Supplier.tenant_id == tenant_id,
                        Supplier.phone == clean_phone,
                        Supplier.id != supplier_id,
                    )
                    .first()
                )
                if existing_phone:
                    raise ConflictException(f"Supplier with phone '{clean_phone}' already exists ({existing_phone.name})")

        for key, value in update_data.items():

            if key == "email" and value is not None:
                value = str(value)

            setattr(
                supplier,
                key,
                value
            )

        try:
            self.db.commit()
            self.db.refresh(supplier)

        except Exception:
            self.db.rollback()
            raise

        return supplier

    def update_supplier_status(
        self,
        tenant_id: int,
        supplier_id: int,
        is_active: bool,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Supplier:

        supplier = self.get_supplier(
            tenant_id,
            supplier_id,
            user=user,
            store_id=store_id,
        )

        supplier.is_active = is_active

        try:
            self.db.commit()
            self.db.refresh(supplier)

        except Exception:
            self.db.rollback()
            raise

        return supplier

    def delete_supplier(
        self,
        tenant_id: int,
        supplier_id: int,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> dict:
        supplier = self.get_supplier(tenant_id, supplier_id, user=user, store_id=store_id)

        # Check if supplier has associated Purchase Orders
        po_count = (
            self.db.query(PurchaseOrder)
            .filter(
                PurchaseOrder.tenant_id == tenant_id,
                PurchaseOrder.supplier_id == supplier_id,
            )
            .count()
        )
        if po_count > 0:
            raise ConflictException(
                f"Cannot delete supplier: {po_count} purchase order(s) are associated with this supplier. Consider deactivating the supplier instead."
            )

        try:
            self.db.delete(supplier)
            self.db.commit()
            return {
                "success": True,
                "message": "Supplier deleted successfully",
                "data": {"id": supplier_id},
            }
        except Exception:
            self.db.rollback()
            raise

    def search_suppliers(
        self,
        tenant_id: int,
        search: str,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ) -> Union[list[SupplierResponse], SupplierEmptyResponse]:

        search = search.strip()

        if not search:
            raise AppException(
                "Search term cannot be empty"
            )

        term = f"%{search}%"
        query = (
            self.db.query(Supplier)
            .filter(
                Supplier.tenant_id == tenant_id,
                or_(
                    Supplier.name.ilike(term),
                    Supplier.phone.ilike(term),
                    Supplier.contact_person.ilike(term),
                    Supplier.gstin.ilike(term),
                ),
            )
        )
        query, _ = self._apply_supplier_store_scope(query, tenant_id, store_id=store_id, user=user)
        suppliers = query.order_by(Supplier.name.asc()).all()

        if not suppliers:
            return SupplierEmptyResponse(
                success=True,
                message="No suppliers found matching the search",
                data=[],
            )

        return [SupplierResponse.model_validate(s) for s in suppliers]

    def search_suppliers_with_counts(
        self,
        tenant_id: int,
        search: str,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ) -> dict:
        from app.utils.pagination import count_boolean_flag, paginate_query

        search = search.strip()
        if not search:
            raise AppException("Search term cannot be empty")

        term = f"%{search}%"
        base_query = self.db.query(Supplier).filter(Supplier.tenant_id == tenant_id)
        base_query, effective_store_id = self._apply_supplier_store_scope(
            base_query, tenant_id, store_id=store_id, user=user
        )
        query = (
            base_query
            .filter(
                or_(
                    Supplier.name.ilike(term),
                    Supplier.phone.ilike(term),
                    Supplier.contact_person.ilike(term),
                    Supplier.gstin.ilike(term),
                ),
            )
            .order_by(Supplier.name.asc())
        )
        suppliers, total, eff_page, eff_size, total_pages = paginate_query(
            query, page=page, page_size=page_size
        )
        if effective_store_id is not None:
            total_c = base_query.count()
            active_c = base_query.filter(Supplier.is_active.is_(True)).count()
            counts = {"total": total_c, "active": active_c, "inactive": total_c - active_c}
        else:
            counts = count_boolean_flag(self.db, Supplier, tenant_id, Supplier.is_active)
        return {
            "success": True,
            "message": "Suppliers retrieved successfully" if suppliers else "No suppliers found matching the search",
            "items": [SupplierResponse.model_validate(s) for s in suppliers],
            "total": total,
            "page": eff_page,
            "page_size": eff_size,
            "total_pages": total_pages,
            "counts": counts,
        }

    def supplier_stats(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user: Optional[Any] = None,
    ) -> dict:

        base_query = self.db.query(Supplier).filter(Supplier.tenant_id == tenant_id)
        base_query, _ = self._apply_supplier_store_scope(base_query, tenant_id, store_id=store_id, user=user)
        total_suppliers = base_query.count()
        active_suppliers = base_query.filter(Supplier.is_active.is_(True)).count()
        inactive_suppliers = base_query.filter(Supplier.is_active.is_(False)).count()

        return {
            "total_suppliers": total_suppliers,
            "active_suppliers": active_suppliers,
            "inactive_suppliers": inactive_suppliers,
        }

    def get_suppliers_summary(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> dict:
        base_query = self.db.query(Supplier).filter(Supplier.tenant_id == tenant_id)
        if store_id is not None:
            base_query = base_query.filter(self._store_supplier_filter(tenant_id, store_id))
        total_suppliers = base_query.count()
        active_suppliers = base_query.filter(Supplier.is_active.is_(True)).count()
        inactive_suppliers = base_query.filter(Supplier.is_active.is_(False)).count()

        spend_filters = [
            PurchaseOrder.tenant_id == tenant_id,
            PurchaseOrder.status.in_(["received", "completed"]),
        ]
        pending_filters = [
            PurchaseOrder.tenant_id == tenant_id,
            PurchaseOrder.status.in_(["draft", "pending", "ordered"]),
        ]
        top_filters = [
            Supplier.tenant_id == tenant_id,
            PurchaseOrder.tenant_id == tenant_id,
            PurchaseOrder.status.in_(["received", "completed"]),
        ]
        if store_id is not None:
            spend_filters.append(PurchaseOrder.store_id == store_id)
            pending_filters.append(PurchaseOrder.store_id == store_id)
            top_filters.append(PurchaseOrder.store_id == store_id)

        total_spend = (
            self.db.query(func.coalesce(func.sum(PurchaseOrder.total_amount), 0))
            .filter(*spend_filters)
            .scalar()
            or Decimal("0.00")
        )

        pending_orders = (
            self.db.query(PurchaseOrder)
            .filter(*pending_filters)
            .count()
        )

        top_rows = (
            self.db.query(
                Supplier.id.label("supplier_id"),
                Supplier.name.label("supplier_name"),
                func.count(PurchaseOrder.id).label("total_orders"),
                func.coalesce(func.sum(PurchaseOrder.total_amount), 0).label("total_spend"),
            )
            .join(PurchaseOrder, PurchaseOrder.supplier_id == Supplier.id)
            .filter(*top_filters)
            .group_by(Supplier.id, Supplier.name)
            .order_by(func.sum(PurchaseOrder.total_amount).desc())
            .limit(5)
            .all()
        )

        top_suppliers = [
            {
                "supplier_id": r.supplier_id,
                "supplier_name": r.supplier_name,
                "total_orders": r.total_orders,
                "total_spend": Decimal(str(r.total_spend)),
            }
            for r in top_rows
        ]

        return {
            "success": True,
            "total_suppliers": total_suppliers,
            "active_suppliers": active_suppliers,
            "inactive_suppliers": inactive_suppliers,
            "total_spend": Decimal(str(total_spend)),
            "pending_orders_count": pending_orders,
            "top_suppliers": top_suppliers,
        }

    def get_supplier_products(
        self,
        tenant_id: int,
        supplier_id: int,
        store_id: Optional[int] = None,
    ) -> dict:
        supplier = self.get_supplier(tenant_id, supplier_id)

        po_filters = [
            PurchaseOrder.tenant_id == tenant_id,
            PurchaseOrder.supplier_id == supplier_id,
        ]
        if store_id is not None:
            po_filters.append(PurchaseOrder.store_id == store_id)

        rows = (
            self.db.query(
                Product.id.label("product_id"),
                Product.name.label("product_name"),
                Product.sku.label("sku"),
                func.sum(PurchaseOrderItem.quantity).label("total_quantity_purchased"),
                func.max(PurchaseOrderItem.unit_cost).label("last_purchase_price"),
                func.max(PurchaseOrder.created_at).label("last_purchased_at"),
            )
            .join(PurchaseOrderItem, PurchaseOrderItem.product_id == Product.id)
            .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderItem.po_id)
            .filter(*po_filters)
            .group_by(Product.id, Product.name, Product.sku)
            .order_by(Product.name.asc())
            .all()
        )

        products_data = [
            {
                "product_id": r.product_id,
                "product_name": r.product_name,
                "sku": r.sku,
                "total_quantity_purchased": Decimal(str(r.total_quantity_purchased or 0)),
                "last_purchase_price": Decimal(str(r.last_purchase_price or 0)),
                "last_purchased_at": r.last_purchased_at,
            }
            for r in rows
        ]

        return {
            "success": True,
            "supplier_id": supplier.id,
            "supplier_name": supplier.name,
            "total_products": len(products_data),
            "data": products_data,
        }

    def get_purchase_history(
        self,
        tenant_id: int,
        supplier_id: int,
        status: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        store_id: Optional[int] = None,
    ) -> SupplierPurchaseHistoryResponse:

        supplier = self.get_supplier(
            tenant_id,
            supplier_id,
        )

        query = (
            self.db.query(PurchaseOrder)
            .options(selectinload(PurchaseOrder.items))
            .filter(
                PurchaseOrder.tenant_id == tenant_id,
                PurchaseOrder.supplier_id == supplier_id,
            )
        )

        if store_id is not None:
            query = query.filter(PurchaseOrder.store_id == store_id)

        if status:
            query = query.filter(PurchaseOrder.status == status)

        query = query.order_by(
            PurchaseOrder.created_at.desc()
        )

        total_purchases_all = query.count()

        if page is not None and page_size is not None:
            offset = (page - 1) * page_size
            query = query.offset(offset).limit(page_size)

        purchases = query.all()

        serialized_purchases = [
            PurchaseOrderResponse.model_validate(p)
            for p in purchases
        ]

        total_amount_spent = sum(
            (Decimal(str(p.total_amount or 0)) for p in purchases),
            Decimal("0.00"),
        )

        return SupplierPurchaseHistoryResponse(
            supplier_id=supplier.id,
            supplier_name=supplier.name,
            total_purchases=total_purchases_all,
            total_amount_spent=total_amount_spent,
            purchase_history=serialized_purchases,
            message=(
                "No purchase history found for this supplier"
                if not serialized_purchases
                else "Purchase history retrieved successfully"
            ),
        )