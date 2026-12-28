from datetime import datetime, time
from decimal import Decimal
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from fastapi.exceptions import RequestValidationError
from app.core.exceptions import AppException, BadRequestException, ConflictException, NotFoundException
from app.utils.location_verifier import verify_address_city_match
from app.utils.india_districts import validate_state_district_match
from app.models.coupon import Coupon
from app.models.document_setting import DocumentSetting
from app.models.grn import GRN
from app.models.inventory import Inventory, StockMovement
from app.models.invoice import Invoice
from app.models.invoice_item_return import InvoiceItemReturn
from app.models.order import Order
from app.models.pos_held_cart import POSHeldCart
from app.models.pos_shift import POSShift
from app.models.product import Product
from app.models.product_batch import ProductBatch
from app.models.purchase_order import PurchaseOrder
from app.models.purchase_order_return import PurchaseOrderReturn
from app.models.review import Review
from app.models.saas_plan_entitlement import EntitlementDimension
from app.models.sale import Sale
from app.models.store import Store
from app.models.store_expense import StoreExpense
from app.models.store_target import StoreTarget
from app.models.store_transfer import StoreTransfer
from app.models.storefront_setting import StorefrontSetting
from app.models.user import User
from app.models.warehouse import Warehouse
from app.models.whatsapp import KhataFollowup, WhatsAppLog, WhatsAppSetting
from app.repositories.store_repo import StoreRepository
from app.schemas.store import StoreCreate, StoreUpdate
from app.services.saas_entitlement_service import SaaSEntitlementService


class StoreService:

    def __init__(self, db: Session):
        self.db = db
        self.repo = StoreRepository(db)

    def _enforce_store_quota(self, tenant_id: int) -> None:
        """Enforce SaaS STORES entitlement limit with tenant row lock."""
        entitlement_svc = SaaSEntitlementService(self.db)
        entitlement_svc.require_limit(
            tenant_id=tenant_id,
            dimension=EntitlementDimension.STORES,
            requested_amount=1,
            lock_tenant=True,
        )

    def _unset_other_main_stores(self, tenant_id: int, exclude_store_id: int | None = None) -> int | None:
        """Demote existing main store(s) to guarantee only one main store exists per tenant."""
        query = self.db.query(Store).filter(
            Store.tenant_id == tenant_id,
            Store.is_main == True,
        )
        if exclude_store_id is not None:
            query = query.filter(Store.id != exclude_store_id)

        prev = query.first()
        prev_id = prev.id if prev else None
        query.update({"is_main": False}, synchronize_session=False)
        return prev_id

    def create_store(self, tenant_id: int, data: StoreCreate) -> Store:

        if self.repo.get_by_name(data.name, tenant_id):
            raise ConflictException("Store name already exists")

        if data.code and self.repo.get_by_code(data.code, tenant_id):
            raise ConflictException("Store code already exists")

        # Atomic tenant lock & quota check
        self._enforce_store_quota(tenant_id)

        if data.is_main:
            self._unset_other_main_stores(tenant_id)

        store_data = data.model_dump()
        # Respect explicitly provided is_warehouse boolean, or fallback to not is_main if omitted
        if store_data.get("is_warehouse") is None:
            store_data["is_warehouse"] = not data.is_main

        store = Store(
            tenant_id=tenant_id,
            **store_data
        )

        store = self.repo.create(store)
        if data.gstin is not None:
            self._sync_store_gstin(tenant_id, store.id, data.gstin)
        self.db.commit()
        self.db.refresh(store)
        if data.gstin is not None:
            store.gstin = data.gstin
        return store

    def _sync_store_gstin(self, tenant_id: int, store_id: int, gstin: str | None) -> None:
        """Persist per-store GSTIN into the store's DocumentSetting record."""
        setting = (
            self.db.query(DocumentSetting)
            .filter(
                DocumentSetting.tenant_id == tenant_id,
                DocumentSetting.store_id == store_id,
            )
            .first()
        )
        if setting is not None:
            setting.gstin = gstin
        elif gstin is not None:
            tenant_setting = (
                self.db.query(DocumentSetting)
                .filter(
                    DocumentSetting.tenant_id == tenant_id,
                    DocumentSetting.store_id.is_(None),
                )
                .first()
            )
            setting = DocumentSetting(
                tenant_id=tenant_id,
                store_id=store_id,
                gstin=gstin,
                show_gstin=tenant_setting.show_gstin if tenant_setting is not None else True,
                show_qr=tenant_setting.show_qr if tenant_setting is not None else True,
                show_signature=tenant_setting.show_signature if tenant_setting is not None else False,
                show_payment_details=tenant_setting.show_payment_details if tenant_setting is not None else True,
            )
            self.db.add(setting)

    def _hydrate_store_gstins(self, tenant_id: int, stores: list[Store]) -> None:
        """Populate transient Store.gstin from per-store DocumentSetting records."""
        store_ids = [s.id for s in stores if s is not None and s.id is not None]
        if not store_ids:
            return
        rows = (
            self.db.query(DocumentSetting.store_id, DocumentSetting.gstin)
            .filter(
                DocumentSetting.tenant_id == tenant_id,
                DocumentSetting.store_id.in_(store_ids),
                DocumentSetting.gstin.isnot(None),
            )
            .all()
        )
        gstin_map = {sid: val for sid, val in rows if val}
        for s in stores:
            if s.id in gstin_map and not s.gstin:
                s.gstin = gstin_map[s.id]

    def get_store(self, tenant_id: int, store_id: int, include_inactive: bool = False) -> Store:

        store = self.repo.get_by_id(store_id, tenant_id, include_inactive=include_inactive)

        if not store:
            raise NotFoundException("Store not found")

        self._hydrate_store_gstins(tenant_id, [store])
        return store

    def list_stores(
        self,
        tenant_id: int,
        store_id: int | None = None,
        store_ids: list[int] | None = None,
        include_inactive: bool = False,
        is_active: bool | None = None,
        search: str | None = None,
        is_warehouse: bool | None = None,
    ) -> list[Store]:
        if store_id is not None:
            effective_include_inactive = include_inactive or (is_active is False)
            store = self.repo.get_by_id(
                store_id,
                tenant_id,
                include_inactive=effective_include_inactive,
            )
            if not store:
                return []
            if is_active is not None and store.is_active != is_active:
                return []
            if search and search.strip():
                term = search.strip().lower()
                matches = (
                    term in (store.name or "").lower()
                    or term in (store.code or "").lower()
                    or term in (store.city or "").lower()
                    or term in (store.district or "").lower()
                )
                if not matches:
                    return []
            if is_warehouse is not None and store.is_warehouse != is_warehouse:
                return []
            self._hydrate_store_gstins(tenant_id, [store])
            return [store]
        stores = self.repo.list_stores(
            tenant_id=tenant_id,
            include_inactive=include_inactive,
            is_active=is_active,
            search=search,
            is_warehouse=is_warehouse,
            store_ids=store_ids,
        )
        self._hydrate_store_gstins(tenant_id, stores)
        return stores

    def list_stores_with_counts(
        self,
        tenant_id: int,
        store_id: int | None = None,
        store_ids: list[int] | None = None,
        include_inactive: bool = False,
        is_active: bool | None = None,
        search: str | None = None,
        is_warehouse: bool | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> dict:
        from app.utils.pagination import compute_total_pages
        items = self.list_stores(
            tenant_id=tenant_id,
            store_id=store_id,
            store_ids=store_ids,
            include_inactive=include_inactive,
            is_active=is_active,
            search=search,
            is_warehouse=is_warehouse,
        )
        total = len(items)
        if page is not None or page_size is not None:
            eff_page = page if (page is not None and page >= 1) else 1
            eff_size = page_size if (page_size is not None and page_size >= 1) else 20
            offset = (eff_page - 1) * eff_size
            paged_items = items[offset : offset + eff_size]
            total_pages = compute_total_pages(total, eff_size)
        else:
            paged_items = items
            eff_page = 1
            eff_size = total
            total_pages = 1 if total > 0 else 0

        counts = self.repo.get_counts(tenant_id=tenant_id, store_id=store_id, store_ids=store_ids)
        return {
            "success": True,
            "message": "Stores retrieved successfully" if paged_items else "No stores found",
            "items": paged_items,
            "total": total,
            "page": eff_page,
            "page_size": eff_size,
            "total_pages": total_pages,
            "counts": counts,
        }

    def update_store(self, tenant_id: int, store_id: int, data: StoreUpdate) -> Store:

        store = self.get_store(tenant_id, store_id, include_inactive=True)

        update_data = data.model_dump(exclude_unset=True)

        # Reject explicit nulls for non-nullable DB boolean columns
        for bool_field in ("is_main", "is_active", "is_warehouse"):
            if bool_field in update_data and update_data[bool_field] is None:
                raise BadRequestException(f"{bool_field} cannot be null")

        effective_is_active = update_data.get("is_active", store.is_active)

        # Prevent setting an inactive store as main (already inactive or deactivated in same call)
        if update_data.get("is_main") is True and not effective_is_active:
            raise ConflictException(
                "Cannot set an inactive store as main store. Please activate it first."
            )

        # Quota check only when reactivating: False -> True
        if not store.is_active and effective_is_active is True:
            self._enforce_store_quota(tenant_id)
        elif store.is_active and effective_is_active is False:
            self._ensure_main_store_can_deactivate(tenant_id, store)
            self._ensure_no_open_pos_shifts(tenant_id, store_id, action="deactivate")

        if "name" in update_data:
            if update_data["name"] is None:
                raise BadRequestException("Store name cannot be null")
            existing = self.repo.get_by_name(update_data["name"], tenant_id)
            if existing and existing.id != store_id:
                raise ConflictException("Store name already exists")

        # Validate effective address-city consistency for partial updates
        has_address_update = "address" in update_data
        has_city_update = "city" in update_data
        has_pincode_update = "pincode" in update_data

        if has_address_update or has_city_update or has_pincode_update:
            effective_address = update_data.get("address", store.address)
            effective_city = update_data.get("city", store.city)
            effective_pincode = update_data.get("pincode", store.pincode)

            if effective_address and effective_city:
                try:
                    verify_address_city_match(
                        effective_address,
                        effective_city,
                        pincode=effective_pincode,
                    )
                except ValueError as exc:
                    loc_field = "address" if has_address_update else "city"
                    raise RequestValidationError(
                        [
                            {
                                "type": "value_error",
                                "loc": ("body", loc_field),
                                "msg": str(exc),
                                "input": getattr(data, loc_field),
                            }
                        ]
                    )

        # Validate effective state-district consistency for partial updates
        has_state_update = "state" in update_data
        has_district_update = "district" in update_data

        if has_state_update or has_district_update:
            effective_state = update_data.get("state", store.state)
            effective_district = update_data.get("district", store.district)

            if effective_state and effective_district:
                try:
                    canonical_district = validate_state_district_match(
                        effective_state,
                        effective_district,
                    )
                    if has_district_update:
                        update_data["district"] = canonical_district
                except ValueError as exc:
                    loc_field = "district" if has_district_update else "state"
                    raise RequestValidationError(
                        [
                            {
                                "type": "value_error",
                                "loc": ("body", loc_field),
                                "msg": str(exc),
                                "input": getattr(data, loc_field),
                            }
                        ]
                    )
            elif not effective_state and effective_district:
                loc_field = "district" if has_district_update else "state"
                raise RequestValidationError(
                    [
                        {
                            "type": "value_error",
                            "loc": ("body", loc_field),
                            "msg": "State is required when district is provided",
                            "input": getattr(data, loc_field),
                        }
                    ]
                )

        if update_data.get("is_main") is True:
            self._unset_other_main_stores(tenant_id, exclude_store_id=store_id)

        for key, value in update_data.items():
            setattr(store, key, value)

        if "gstin" in update_data:
            self._sync_store_gstin(tenant_id, store.id, update_data["gstin"])

        updated = self.repo.update(store)
        if "gstin" in update_data:
            updated.gstin = update_data["gstin"]
        else:
            self._hydrate_store_gstins(tenant_id, [updated])
        return updated

    def _find_linked_store_records(self, store_id: int) -> list[str]:
        """Return labels for any database records referencing this store."""
        checks = [
            ("assigned staff user(s)", User, User.store_id == store_id),
            ("warehouse record(s)", Warehouse, Warehouse.store_id == store_id),
            ("inventory record(s)", Inventory, Inventory.store_id == store_id),
            ("stock movement(s)", StockMovement, StockMovement.store_id == store_id),
            ("product batch(es)", ProductBatch, ProductBatch.store_id == store_id),
            ("order(s)", Order, Order.store_id == store_id),
            ("invoice(s)", Invoice, Invoice.store_id == store_id),
            ("invoice item return(s)", InvoiceItemReturn, InvoiceItemReturn.store_id == store_id),
            ("POS sale(s)", Sale, Sale.store_id == store_id),
            ("POS shift(s)", POSShift, POSShift.store_id == store_id),
            ("held POS cart(s)", POSHeldCart, POSHeldCart.store_id == store_id),
            ("purchase order(s)", PurchaseOrder, PurchaseOrder.store_id == store_id),
            ("purchase order return(s)", PurchaseOrderReturn, PurchaseOrderReturn.store_id == store_id),
            ("GRN record(s)", GRN, GRN.store_id == store_id),
            (
                "store transfer(s)",
                StoreTransfer,
                or_(
                    StoreTransfer.source_store_id == store_id,
                    StoreTransfer.destination_store_id == store_id,
                ),
            ),
            ("store expense(s)", StoreExpense, StoreExpense.store_id == store_id),
            ("store target(s)", StoreTarget, StoreTarget.store_id == store_id),
            ("storefront setting(s)", StorefrontSetting, StorefrontSetting.store_id == store_id),
            ("document setting(s)", DocumentSetting, DocumentSetting.store_id == store_id),
            ("coupon(s)", Coupon, Coupon.store_id == store_id),
            ("product review(s)", Review, Review.store_id == store_id),
            ("WhatsApp setting(s)", WhatsAppSetting, WhatsAppSetting.store_id == store_id),
            ("WhatsApp log(s)", WhatsAppLog, WhatsAppLog.store_id == store_id),
            ("Khata follow-up(s)", KhataFollowup, KhataFollowup.store_id == store_id),
        ]
        found: list[str] = []
        for label, model, criterion in checks:
            if self.db.query(model.id).filter(criterion).first() is not None:
                found.append(label)
        return found

    def _permanent_delete_store(self, tenant_id: int, store_id: int) -> None:
        """Hard-delete a store only when it is non-main and has zero linked records."""
        store = self.get_store(tenant_id, store_id, include_inactive=True)

        if store.is_main:
            raise ConflictException(
                "Cannot permanently delete the main store. Please designate another store as main first."
            )

        linked = self._find_linked_store_records(store_id)
        if linked:
            refs = ", ".join(linked)
            raise ConflictException(
                f"Cannot permanently delete store because it still has linked records ({refs}). "
                "Please remove or reassign all linked data first, or keep the store inactive."
            )

        try:
            self.repo.hard_delete(store)
        except IntegrityError:
            self.db.rollback()
            raise ConflictException(
                "Cannot permanently delete store because linked database records exist. "
                "Please remove or reassign all linked data first, or keep the store inactive."
            )

    def _ensure_main_store_can_deactivate(self, tenant_id: int, store: Store) -> None:
        """Prevent deactivating/soft-deleting the main store while other active stores exist."""
        if not store.is_main:
            return
        other_active = self.db.query(Store).filter(
            Store.tenant_id == tenant_id,
            Store.id != store.id,
            Store.is_active == True,
        ).first()
        if other_active:
            raise ConflictException(
                "Cannot deactivate the main store. Please designate another store as main first."
            )

    def _ensure_no_open_pos_shifts(
        self,
        tenant_id: int,
        store_id: int,
        action: str = "deactivate",
    ) -> None:
        """Prevent deactivating or soft-deleting a store while open POS shifts exist."""
        active_shifts = (
            self.db.query(POSShift)
            .filter(
                POSShift.store_id == store_id,
                POSShift.tenant_id == tenant_id,
                POSShift.status == "open",
            )
            .count()
        )
        if active_shifts > 0:
            raise ConflictException(
                f"Cannot {action} store with {active_shifts} active POS shift(s). Please close open shifts first."
            )

    def delete_store(
        self,
        tenant_id: int,
        store_id: int,
        permanent: bool = False,
    ) -> Store | None:
        if permanent:
            self._permanent_delete_store(tenant_id, store_id)
            return None

        store = self.get_store(tenant_id, store_id, include_inactive=True)
        if not store.is_active:
            raise ConflictException(
                "Store is already deactivated/soft-deleted. Pass permanent=true to permanently delete it (if empty), "
                "or use PATCH /activate to restore it."
            )

        self._ensure_main_store_can_deactivate(tenant_id, store)
        self._ensure_no_open_pos_shifts(tenant_id, store_id, action="delete")

        inventory_exists = (
            self.db.query(Inventory)
            .filter(
                Inventory.store_id == store_id,
                Inventory.tenant_id == tenant_id,
                Inventory.batch_id.is_(None),
            )
            .first()
        )

        if inventory_exists:
            raise ConflictException(
                "Cannot delete store because inventory exists"
            )

        movement_exists = (
            self.db.query(StockMovement)
            .filter(
                StockMovement.store_id == store_id,
                StockMovement.tenant_id == tenant_id
            )
            .first()
        )

        if movement_exists:
            raise ConflictException(
                "Cannot delete store because stock movements exist"
            )

        return self.repo.soft_delete(store)

    def set_main_store(self, tenant_id: int, store_id: int) -> dict:
        store = self.get_store(tenant_id, store_id, include_inactive=True)
        if not store.is_active:
            raise ConflictException("Cannot set an inactive store as main store. Please activate it first.")

        prev_id = self._unset_other_main_stores(tenant_id, exclude_store_id=store_id)
        store.is_main = True
        self.db.commit()
        self.db.refresh(store)
        return {
            "success": True,
            "message": "Store designated as main store successfully",
            "store_id": store.id,
            "previous_main_store_id": prev_id,
            "is_main": True,
        }

    def activate_store(self, tenant_id: int, store_id: int) -> dict:
        store = self.get_store(tenant_id, store_id, include_inactive=True)
        if store.is_active:
            return {
                "success": True,
                "message": "Store is already active",
                "store_id": store.id,
                "is_active": True,
            }

        # Quota check
        self._enforce_store_quota(tenant_id)

        store.is_active = True
        self.db.commit()
        self.db.refresh(store)
        return {
            "success": True,
            "message": "Store activated successfully",
            "store_id": store.id,
            "is_active": True,
        }

    def deactivate_store(self, tenant_id: int, store_id: int) -> dict:
        store = self.get_store(tenant_id, store_id, include_inactive=True)
        if not store.is_active:
            return {
                "success": True,
                "message": "Store is already deactivated",
                "store_id": store.id,
                "is_active": False,
            }

        self._ensure_main_store_can_deactivate(tenant_id, store)
        self._ensure_no_open_pos_shifts(tenant_id, store_id, action="deactivate")

        store.is_active = False
        self.db.commit()
        self.db.refresh(store)
        return {
            "success": True,
            "message": "Store deactivated successfully",
            "store_id": store.id,
            "is_active": False,
        }

    def get_store_staff(self, tenant_id: int, store_id: int) -> dict:
        store = self.get_store(tenant_id, store_id, include_inactive=True)

        users = (
            self.db.query(User)
            .filter(
                User.tenant_id == tenant_id,
                User.store_id == store_id,
                User.is_deleted == False,
            )
            .order_by(User.id.asc())
            .all()
        )

        staff_list = []
        for u in users:
            role_name = u.role.name if getattr(u, "role", None) else "staff"
            staff_list.append(
                {
                    "id": u.id,
                    "full_name": u.full_name,
                    "email": u.email,
                    "phone": u.phone,
                    "role": role_name,
                    "is_active": u.is_active,
                }
            )

        return {
            "store_id": store.id,
            "store_name": store.name,
            "total_staff": len(staff_list),
            "staff": staff_list,
        }

    def get_store_summary(self, tenant_id: int, store_id: int) -> dict:
        store = self.get_store(tenant_id, store_id, include_inactive=True)

        today_start = datetime.combine(datetime.utcnow().date(), time.min)

        # Today's sales and orders
        today_stats = (
            self.db.query(
                func.coalesce(func.sum(Order.total_amount), Decimal("0.00")),
                func.count(Order.id),
            )
            .filter(
                Order.tenant_id == tenant_id,
                Order.store_id == store_id,
                Order.created_at >= today_start,
                Order.status != "cancelled",
            )
            .first()
        )
        today_sales = today_stats[0] if today_stats else Decimal("0.00")
        today_orders = today_stats[1] if today_stats else 0

        # Lifetime orders count
        total_orders = (
            self.db.query(func.count(Order.id))
            .filter(
                Order.tenant_id == tenant_id,
                Order.store_id == store_id,
            )
            .scalar()
            or 0
        )

        # Total assigned staff
        staff_count = (
            self.db.query(func.count(User.id))
            .filter(
                User.tenant_id == tenant_id,
                User.store_id == store_id,
                User.is_deleted == False,
            )
            .scalar()
            or 0
        )

        # Active POS shifts
        open_shifts = (
            self.db.query(func.count(POSShift.id))
            .filter(
                POSShift.tenant_id == tenant_id,
                POSShift.store_id == store_id,
                POSShift.status == "open",
            )
            .scalar()
            or 0
        )

        # Inventory metrics
        inv_items = (
            self.db.query(Inventory)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == store_id,
                Inventory.batch_id.is_(None),
            )
            .all()
        )
        total_inv = len(inv_items)
        low_stock = sum(
            1
            for item in inv_items
            if Decimal(str(item.quantity)) <= item.min_stock_level
            and Decimal(str(item.quantity)) > 0
        )
        out_of_stock = sum(
            1 for item in inv_items if Decimal(str(item.quantity)) <= 0
        )

        return {
            "store_id": store.id,
            "store_name": store.name,
            "code": store.code,
            "is_main": store.is_main,
            "is_active": store.is_active,
            "is_warehouse": store.is_warehouse,
            "today_sales_amount": Decimal(str(today_sales)),
            "today_orders_count": today_orders,
            "total_orders_count": total_orders,
            "total_staff_count": staff_count,
            "active_pos_shifts_count": open_shifts,
            "total_inventory_items": total_inv,
            "low_stock_items_count": low_stock,
            "out_of_stock_items_count": out_of_stock,
        }

    def get_store_inventory_summary(self, tenant_id: int, store_id: int) -> dict:
        store = self.get_store(tenant_id, store_id, include_inactive=True)

        results = (
            self.db.query(
                Inventory.quantity,
                Inventory.min_stock_level,
                Product.selling_price,
            )
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == store_id,
                Inventory.batch_id.is_(None),
            )
            .all()
        )

        total_skus = len(results)
        total_quantity = Decimal("0.00")
        total_value = Decimal("0.00")
        in_stock_count = 0
        low_stock_count = 0
        out_of_stock_count = 0

        for qty, min_stock, price in results:
            q = Decimal(str(qty or 0))
            p = Decimal(str(price or 0))
            total_quantity += q
            total_value += q * p

            if q <= 0:
                out_of_stock_count += 1
            elif q <= (min_stock or 0):
                low_stock_count += 1
            else:
                in_stock_count += 1

        return {
            "store_id": store.id,
            "store_name": store.name,
            "total_skus": total_skus,
            "total_stock_quantity": total_quantity,
            "total_stock_value": total_value,
            "in_stock_skus": in_stock_count,
            "low_stock_skus": low_stock_count,
            "out_of_stock_skus": out_of_stock_count,
        }

    def close_store_eod(
        self,
        tenant_id: int,
        store_id: int,
        data,
        user=None,
    ):
        from datetime import date, datetime, time, timedelta
        from sqlalchemy import func
        from app.models.invoice import Invoice
        from app.models.order import Order
        from app.models.payment import Payment
        from app.models.pos_shift import POSShift
        from app.models.refund import Refund
        from app.models.store_eod_report import StoreEODReport
        from app.models.store_expense import StoreExpense
        from app.services.audit_service import AuditService

        store = self.get_store(tenant_id, store_id)

        if data.business_date:
            try:
                biz_date = date.fromisoformat(data.business_date)
            except ValueError as exc:
                raise AppException("business_date must be in YYYY-MM-DD format", status_code=422) from exc
        else:
            biz_date = datetime.utcnow().date()

        existing = (
            self.db.query(StoreEODReport)
            .filter(
                StoreEODReport.tenant_id == tenant_id,
                StoreEODReport.store_id == store.id,
                StoreEODReport.business_date == biz_date,
            )
            .first()
        )
        if existing is not None:
            raise ConflictException(
                f"End-of-Day report already closed for store {store.id} on {biz_date.isoformat()}"
            )

        open_shift = (
            self.db.query(POSShift.id)
            .filter(
                POSShift.tenant_id == tenant_id,
                POSShift.store_id == store.id,
                POSShift.status == "open",
            )
            .first()
        )
        if open_shift is not None:
            raise ConflictException(
                "Cannot perform Store EOD close while POS shifts are still open. Close or force-close all open shifts first."
            )

        day_start = datetime.combine(biz_date, time.min)
        day_end = day_start + timedelta(days=1)

        closed_shifts = (
            self.db.query(POSShift)
            .filter(
                POSShift.tenant_id == tenant_id,
                POSShift.store_id == store.id,
                POSShift.status == "closed",
                POSShift.closed_at >= day_start,
                POSShift.closed_at < day_end,
            )
            .all()
        )

        payments = (
            self.db.query(Payment)
            .join(Order, Order.id == Payment.order_id)
            .filter(
                Payment.tenant_id == tenant_id,
                Order.store_id == store.id,
                Payment.status == "completed",
                Payment.created_at >= day_start,
                Payment.created_at < day_end,
            )
            .all()
        )

        cash_sales = Decimal("0.00")
        upi_sales = Decimal("0.00")
        card_sales = Decimal("0.00")
        other_sales = Decimal("0.00")
        for p in payments:
            amt = Decimal(str(p.amount or 0))
            method = (p.payment_method or "").strip().lower()
            if method == "cash":
                cash_sales += amt
            elif method == "upi":
                upi_sales += amt
            elif method in {"card", "credit_card", "debit_card"}:
                card_sales += amt
            else:
                other_sales += amt

        total_sales = cash_sales + upi_sales + card_sales + other_sales

        refunds_total = Decimal(
            str(
                self.db.query(func.coalesce(func.sum(Refund.refund_amount), 0))
                .join(Invoice, Invoice.id == Refund.invoice_id)
                .filter(
                    Refund.tenant_id == tenant_id,
                    Invoice.store_id == store.id,
                    Refund.status.in_(["approved", "completed"]),
                    Refund.created_at >= day_start,
                    Refund.created_at < day_end,
                )
                .scalar()
                or 0
            )
        )

        expenses_total = Decimal(
            str(
                self.db.query(func.coalesce(func.sum(StoreExpense.amount), 0))
                .filter(
                    StoreExpense.store_id == store.id,
                    StoreExpense.status == "active",
                    StoreExpense.expense_date == biz_date,
                )
                .scalar()
                or 0
            )
        )

        shift_expected_cash = sum(
            (Decimal(str(s.expected_cash or 0)) for s in closed_shifts),
            Decimal("0.00"),
        )
        shift_counted_cash = sum(
            (Decimal(str(s.closing_cash_counted or 0)) for s in closed_shifts),
            Decimal("0.00"),
        )
        counted_cash = (
            Decimal(str(data.counted_cash))
            if data.counted_cash is not None
            else shift_counted_cash
        )
        expected_cash = shift_expected_cash if closed_shifts else (cash_sales - expenses_total)
        cash_variance = counted_cash - expected_cash

        report = StoreEODReport(
            tenant_id=tenant_id,
            store_id=store.id,
            business_date=biz_date,
            closed_by_user_id=user.id,
            closed_at=datetime.utcnow(),
            closed_shifts_count=len(closed_shifts),
            total_sales=total_sales,
            cash_sales=cash_sales,
            upi_sales=upi_sales,
            card_sales=card_sales,
            other_sales=other_sales,
            refunds_total=refunds_total,
            expenses_total=expenses_total,
            expected_cash=expected_cash,
            counted_cash=counted_cash,
            cash_variance=cash_variance,
            safe_deposit_amount=Decimal(str(data.safe_deposit_amount or 0)),
            bank_deposit_ref=data.bank_deposit_ref,
            notes=data.notes,
        )
        self.db.add(report)
        self.db.commit()
        self.db.refresh(report)

        AuditService(self.db).log(
            tenant_id=tenant_id,
            user_id=user.id,
            store_id=store.id,
            action="store_eod_close",
            resource="store_eod_report",
            resource_id=report.id,
            details={
                "store_id": store.id,
                "business_date": biz_date.isoformat(),
                "total_sales": str(total_sales),
                "cash_variance": str(cash_variance),
            },
            commit=True,
        )
        return report

    def list_store_eod_reports(
        self,
        tenant_id: int,
        store_id: int,
        user=None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        from app.models.store_eod_report import StoreEODReport
        from app.utils.pagination import compute_total_pages

        store = self.get_store(tenant_id, store_id)
        query = self.db.query(StoreEODReport).filter(
            StoreEODReport.tenant_id == tenant_id,
            StoreEODReport.store_id == store.id,
        )
        total = query.count()
        items = (
            query.order_by(StoreEODReport.business_date.desc(), StoreEODReport.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
        }
