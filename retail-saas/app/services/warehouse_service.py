from decimal import Decimal
from typing import Optional
from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import NotFoundException
from app.models.category import Category
from app.models.inventory import Inventory
from app.models.product import Product
from app.models.store import Store
from app.models.warehouse import Warehouse
from app.repositories.warehouse_repo import WarehouseRepository
from app.schemas.warehouse import (
    WarehouseCreate,
    WarehouseUpdate,
)


class WarehouseService:

    def __init__(self, db):
        self.db = db
        self.repo = WarehouseRepository(db)

    def _attach_store_name(self, warehouse: Warehouse) -> Warehouse:
        if warehouse and warehouse.store_id:
            store = (
                self.db.query(Store)
                .filter(Store.id == warehouse.store_id)
                .first()
            )
            warehouse.store_name = store.name if store else None
        elif warehouse:
            warehouse.store_name = None
        return warehouse

    def create(
        self,
        tenant_id: int,
        data: WarehouseCreate,
        user=None,
    ) -> Warehouse:
        if user is not None:
            from app.core.security import is_tenant_wide_authorized, resolve_authorized_store_id

            if data.store_id is not None or not is_tenant_wide_authorized(user, self.db):
                data.store_id = resolve_authorized_store_id(
                    self.db,
                    user,
                    data.store_id,
                    allow_tenant_default=False,
                    missing_store_msg="Access denied: user has no assigned store",
                    cross_store_msg="Access denied: cannot create warehouse for another store",
                    not_found_msg="Store not found",
                )
            else:
                from app.core.tenant import get_request_store_id_ctx

                req_store = get_request_store_id_ctx()
                if req_store is not None:
                    data.store_id = resolve_authorized_store_id(
                        self.db,
                        user,
                        req_store,
                        allow_tenant_default=False,
                        missing_store_msg="Access denied: user has no assigned store",
                        cross_store_msg="Access denied: cannot create warehouse for another store",
                        not_found_msg="Store not found",
                    )
        # 1. Per-tenant duplicate code check
        existing_code = self.repo.get_by_code(tenant_id, data.code)
        if existing_code:
            raise HTTPException(
                status_code=409,
                detail=f"Warehouse code '{data.code}' already exists",
            )

        # 1b. Per-tenant duplicate name check
        if data.name and data.name.strip():
            clean_name = data.name.strip()
            existing_name = (
                self.db.query(Warehouse)
                .filter(
                    Warehouse.tenant_id == tenant_id,
                    func.lower(Warehouse.name) == clean_name.lower(),
                )
                .first()
            )
            if existing_name:
                raise HTTPException(
                    status_code=409,
                    detail=f"Warehouse name '{clean_name}' already exists",
                )

        # 2. Store tenant isolation check
        store_name = None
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
                raise HTTPException(
                    status_code=404,
                    detail="Store not found",
                )
            store_name = store.name

        warehouse = Warehouse(
            tenant_id=tenant_id,
            store_id=data.store_id,
            name=data.name,
            code=data.code,
            address=data.address,
            is_active=True,
        )

        try:
            created = self.repo.create(warehouse)
            created.store_name = store_name
            return created

        except IntegrityError as exc:
            error_message = str(exc).lower()
            if "code" in error_message or "unique" in error_message:
                raise HTTPException(
                    status_code=409,
                    detail="Warehouse code already exists",
                )
            raise HTTPException(
                status_code=400,
                detail="Invalid warehouse data",
            )

    def list(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        store_id: Optional[int] = None,
        page: int = 1,
        page_size: int = 50,
        user=None,
    ) -> list[Warehouse]:
        if user is not None:
            from app.core.security import resolve_effective_store_id

            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view warehouses for another store",
            )
        query = self.db.query(Warehouse).filter(Warehouse.tenant_id == tenant_id)

        if search:
            search_clean = search.strip()
            query = query.filter(
                (Warehouse.name.ilike(f"%{search_clean}%"))
                | (Warehouse.code.ilike(f"%{search_clean}%"))
            )

        if is_active is not None:
            query = query.filter(Warehouse.is_active == is_active)

        if store_id is not None:
            query = query.filter(Warehouse.store_id == store_id)

        warehouses = (
            query.order_by(Warehouse.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        for w in warehouses:
            self._attach_store_name(w)

        return warehouses

    def list_with_counts(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        store_id: Optional[int] = None,
        page: int = 1,
        page_size: int = 50,
        user=None,
    ) -> dict:
        from app.utils.pagination import count_boolean_flag, paginate_query

        if user is not None:
            from app.core.security import resolve_effective_store_id

            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view warehouses for another store",
            )

        query = self.db.query(Warehouse).filter(Warehouse.tenant_id == tenant_id)
        if search:
            search_clean = search.strip()
            query = query.filter(
                (Warehouse.name.ilike(f"%{search_clean}%"))
                | (Warehouse.code.ilike(f"%{search_clean}%"))
            )
        if is_active is not None:
            query = query.filter(Warehouse.is_active == is_active)
        if store_id is not None:
            query = query.filter(Warehouse.store_id == store_id)
        query = query.order_by(Warehouse.created_at.desc())

        warehouses, total, eff_page, eff_size, total_pages = paginate_query(
            query, page=page, page_size=page_size, default_page_size=50
        )
        for w in warehouses:
            self._attach_store_name(w)
        counts = count_boolean_flag(
            self.db,
            Warehouse,
            tenant_id,
            Warehouse.is_active,
            extra_filters=[Warehouse.store_id == store_id] if store_id is not None else None,
        )
        return {
            "success": True,
            "message": "Warehouses retrieved successfully" if warehouses else "No warehouses found",
            "items": warehouses,
            "total": total,
            "page": eff_page,
            "page_size": eff_size,
            "total_pages": total_pages,
            "counts": counts,
        }

    def get(
        self,
        tenant_id: int,
        warehouse_id: int,
        user=None,
    ) -> Warehouse:
        warehouse = self.repo.get_by_id(
            warehouse_id,
            tenant_id,
        )

        if not warehouse:
            raise NotFoundException(
                "Warehouse not found"
            )

        if user is not None:
            from app.core.security import enforce_single_store_access

            enforce_single_store_access(
                self.db,
                user,
                warehouse.store_id,
                cross_store_msg="Access denied: warehouse belongs to another store",
                not_found_msg="Warehouse not found",
            )

        return self._attach_store_name(warehouse)

    def update(
        self,
        tenant_id: int,
        warehouse_id: int,
        data: WarehouseUpdate,
        user=None,
    ) -> Warehouse:
        warehouse = self.get(
            tenant_id,
            warehouse_id,
            user=user,
        )

        update_data = data.model_dump(
            exclude_unset=True
        )

        # 1. Tenant ownership validation for store_id
        if "store_id" in update_data:
            new_store_id = update_data["store_id"]
            if new_store_id is not None:
                if user is not None:
                    from app.core.security import resolve_authorized_store_id

                    resolve_authorized_store_id(
                        self.db,
                        user,
                        new_store_id,
                        allow_tenant_default=False,
                        missing_store_msg="Access denied: user has no assigned store",
                        cross_store_msg="Access denied: cannot assign warehouse to another store",
                        not_found_msg="Store not found",
                    )
                else:
                    store = (
                        self.db.query(Store)
                        .filter(
                            Store.id == new_store_id,
                            Store.tenant_id == tenant_id,
                            Store.is_active.is_(True),
                        )
                        .first()
                    )
                    if not store:
                        raise HTTPException(
                            status_code=404,
                            detail="Store not found",
                        )

        # 2. Duplicate code check for this tenant
        if "code" in update_data and update_data["code"] is not None:
            new_code = update_data["code"]
            existing = (
                self.db.query(Warehouse)
                .filter(
                    Warehouse.tenant_id == tenant_id,
                    Warehouse.code == new_code,
                    Warehouse.id != warehouse_id,
                )
                .first()
            )
            if existing:
                raise HTTPException(
                    status_code=409,
                    detail=f"Warehouse code '{new_code}' already exists",
                )

        # If warehouse_name is present, map it to name
        if 'warehouse_name' in update_data:
            if 'name' not in update_data or not update_data['name']:
                update_data['name'] = update_data['warehouse_name']
            del update_data['warehouse_name']

        # 2b. Duplicate name check for this tenant
        if "name" in update_data and update_data["name"] is not None:
            new_name = update_data["name"].strip()
            existing_name = (
                self.db.query(Warehouse)
                .filter(
                    Warehouse.tenant_id == tenant_id,
                    func.lower(Warehouse.name) == new_name.lower(),
                    Warehouse.id != warehouse_id,
                )
                .first()
            )
            if existing_name:
                raise HTTPException(
                    status_code=409,
                    detail=f"Warehouse name '{new_name}' already exists",
                )

        for field, value in update_data.items():
            setattr(
                warehouse,
                field,
                value,
            )

        try:
            updated = self.repo.update(warehouse)
            return self._attach_store_name(updated)

        except IntegrityError as exc:
            error_message = str(exc).lower()

            if "code" in error_message or "unique" in error_message:
                raise HTTPException(
                    status_code=409,
                    detail="Warehouse code already exists",
                )

            if "store" in error_message:
                raise HTTPException(
                    status_code=404,
                    detail="Store not found",
                )

            raise HTTPException(
                status_code=400,
                detail="Invalid warehouse data",
            )

    def update_status(
        self,
        tenant_id: int,
        warehouse_id: int,
        is_active: bool,
        user=None,
    ) -> Warehouse:
        warehouse = self.get(tenant_id, warehouse_id, user=user)
        warehouse.is_active = is_active
        updated = self.repo.update(warehouse)
        return self._attach_store_name(updated)

    def delete(
        self,
        tenant_id: int,
        warehouse_id: int,
        user=None,
    ) -> dict:
        warehouse = self.get(
            tenant_id,
            warehouse_id,
            user=user,
        )

        # If linked to a store, verify if there is active stock
        if warehouse.store_id:
            active_stock_count = (
                self.db.query(Inventory)
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == warehouse.store_id,
                    Inventory.batch_id.is_(None),
                    Inventory.quantity > 0,
                )
                .count()
            )
            if active_stock_count > 0:
                raise HTTPException(
                    status_code=409,
                    detail=f"Cannot delete warehouse: {active_stock_count} product(s) have active stock stored here",
                )

        try:
            self.repo.delete(warehouse)

        except IntegrityError:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Warehouse cannot be deleted because "
                    "it is being used by other records"
                ),
            )

        return {
            "success": True,
            "message": "Warehouse deleted successfully",
            "data": {"id": warehouse_id},
        }

    def get_stock(
        self,
        tenant_id: int,
        warehouse_id: int,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
        user=None,
    ) -> dict:
        warehouse = self.get(tenant_id, warehouse_id, user=user)

        if not warehouse.store_id:
            return {
                "success": True,
                "warehouse_id": warehouse.id,
                "warehouse_name": warehouse.name,
                "warehouse_code": warehouse.code,
                "store_id": None,
                "total_items": 0,
                "total_quantity": 0,
                "total_stock_value": Decimal("0.00"),
                "page": page,
                "page_size": page_size,
                "data": [],
            }

        query = (
            self.db.query(Inventory, Product, Category.name.label("category_name"))
            .join(Product, Inventory.product_id == Product.id)
            .outerjoin(Category, Product.category_id == Category.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == warehouse.store_id,
                Inventory.batch_id.is_(None),
            )
        )

        if search:
            search_clean = search.strip()
            query = query.filter(
                (Product.name.ilike(f"%{search_clean}%"))
                | (Product.sku.ilike(f"%{search_clean}%"))
            )

        total_items = query.count()
        rows = (
            query.order_by(Product.name.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        stock_items = []
        total_qty = Decimal("0.00")
        total_val = Decimal("0.00")

        # Calculate all totals across the warehouse store
        all_inv = (
            self.db.query(Inventory, Product)
            .join(Product, Inventory.product_id == Product.id)
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == warehouse.store_id,
                Inventory.batch_id.is_(None),
            )
            .all()
        )
        for inv, prod in all_inv:
            qty = inv.quantity or Decimal("0.0000")
            price = (
                prod.cost_price
                if prod.cost_price and prod.cost_price > Decimal("0.00")
                else (prod.price or Decimal("0.00"))
            )
            total_qty += qty
            total_val += qty * price

        for inv, prod, cat_name in rows:
            qty = inv.quantity or Decimal("0.0000")
            price = (
                prod.cost_price
                if prod.cost_price and prod.cost_price > Decimal("0.00")
                else (prod.price or Decimal("0.00"))
            )
            val = qty * price
            stock_items.append(
                {
                    "product_id": prod.id,
                    "product_name": prod.name,
                    "sku": prod.sku,
                    "category_name": cat_name,
                    "quantity": qty,
                    "min_stock_level": inv.min_stock_level,
                    "unit_cost": prod.cost_price,
                    "selling_price": prod.price,
                    "stock_value": val,
                    "is_low_stock": qty <= inv.min_stock_level,
                }
            )

        return {
            "success": True,
            "warehouse_id": warehouse.id,
            "warehouse_name": warehouse.name,
            "warehouse_code": warehouse.code,
            "store_id": warehouse.store_id,
            "total_items": total_items,
            "total_quantity": total_qty,
            "total_stock_value": total_val,
            "page": page,
            "page_size": page_size,
            "data": stock_items,
        }

    def get_transfers(
        self,
        tenant_id: int,
        warehouse_id: int,
        limit: int = 50,
        user=None,
    ) -> dict:
        warehouse = self.get(tenant_id, warehouse_id, user=user)

        if not warehouse.store_id:
            return {
                "success": True,
                "warehouse_id": warehouse.id,
                "warehouse_name": warehouse.name,
                "total_transfers": 0,
                "data": [],
            }

        from app.models.store_transfer import StoreTransfer

        tenant_store_ids = [
            row[0]
            for row in self.db.query(Store.id).filter(Store.tenant_id == tenant_id).all()
        ]
        if not tenant_store_ids:
            transfers = []
        else:
            transfers = (
                self.db.query(StoreTransfer)
                .filter(
                    StoreTransfer.source_store_id.in_(tenant_store_ids),
                    StoreTransfer.destination_store_id.in_(tenant_store_ids),
                    (StoreTransfer.source_store_id == warehouse.store_id)
                    | (StoreTransfer.destination_store_id == warehouse.store_id),
                )
                .order_by(StoreTransfer.created_at.desc())
                .limit(limit)
                .all()
            )

        transfer_items = []
        for t in transfers:
            is_outbound = t.source_store_id == warehouse.store_id
            src = self.db.query(Store).filter(Store.id == t.source_store_id).first()
            dst = self.db.query(Store).filter(Store.id == t.destination_store_id).first()

            transfer_items.append(
                {
                    "transfer_id": t.id,
                    "transfer_number": getattr(t, "transfer_number", f"TR-{t.id:06d}"),
                    "transfer_type": "outbound" if is_outbound else "inbound",
                    "source_store_id": t.source_store_id,
                    "source_store_name": src.name if src else None,
                    "destination_store_id": t.destination_store_id,
                    "destination_store_name": dst.name if dst else None,
                    "status": t.status,
                    "item_count": len(t.items) if hasattr(t, "items") and t.items else 0,
                    "created_at": t.created_at,
                }
            )

        return {
            "success": True,
            "warehouse_id": warehouse.id,
            "warehouse_name": warehouse.name,
            "total_transfers": len(transfer_items),
            "data": transfer_items,
        }

    def dashboard(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        user=None,
    ) -> dict:
        if user is not None:
            from app.core.security import resolve_effective_store_id

            store_id = resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view warehouse dashboard for another store",
            )

        if store_id is not None:
            total = (
                self.db.query(Warehouse)
                .filter(Warehouse.tenant_id == tenant_id, Warehouse.store_id == store_id)
                .count()
            )
            active = (
                self.db.query(Warehouse)
                .filter(
                    Warehouse.tenant_id == tenant_id,
                    Warehouse.store_id == store_id,
                    Warehouse.is_active == True,
                )
                .count()
            )
        else:
            total = self.repo.count(tenant_id)
            active = self.repo.active_count(tenant_id)

        # Calculate stock across warehouses belonging to this tenant (or selected store)
        wh_query = self.db.query(Warehouse.store_id).filter(
            Warehouse.tenant_id == tenant_id,
            Warehouse.store_id.isnot(None),
        )
        if store_id is not None:
            wh_query = wh_query.filter(Warehouse.store_id == store_id)
        linked_store_ids = [
            w.store_id
            for w in wh_query.all()
            if w.store_id is not None
        ]

        total_stock_units = Decimal("0.00")
        total_stock_value = Decimal("0.00")
        total_products_stored = 0

        if linked_store_ids:
            inv_rows = (
                self.db.query(Inventory, Product)
                .join(Product, Inventory.product_id == Product.id)
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id.in_(linked_store_ids),
                    Inventory.batch_id.is_(None),
                )
                .all()
            )
            total_products_stored = len(set(inv.product_id for inv, _ in inv_rows))
            for inv, prod in inv_rows:
                qty = inv.quantity or Decimal("0.0000")
                cost = (
                    prod.cost_price
                    if prod.cost_price and prod.cost_price > Decimal("0.00")
                    else (prod.price or Decimal("0.00"))
                )
                total_stock_units += qty
                total_stock_value += qty * cost

        return {
            "total_warehouses": total,
            "active_warehouses": active,
            "inactive_warehouses": total - active,
            "total_stock_units": Decimal(str(total_stock_units)),
            "total_stock_value": total_stock_value,
            "total_products_stored": total_products_stored,
        }