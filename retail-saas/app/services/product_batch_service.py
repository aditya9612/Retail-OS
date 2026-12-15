import datetime
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.product_batch import ProductBatch
from app.repositories.product_batch_repo import ProductBatchRepository
from app.core.exceptions import ForbiddenException
from app.core.security import has_permission, is_tenant_wide_authorized, resolve_authorized_store_id
from app.constants import permissions
from app.schemas.inventory import StockInRequest
from app.services.inventory_service import InventoryService


class ProductBatchService:
    def __init__(self, db: Session, user):
        self.db = db
        self.user = user
        self.repo = ProductBatchRepository(db)

    def _check_permission(self, permission: str) -> None:
        if not self.user:
            return
        perms = getattr(self.user.role, "permissions", []) if getattr(self.user, "role", None) else []
        if is_tenant_wide_authorized(self.user, self.db) or has_permission(perms, permission):
            return
        raise PermissionError(f"Missing permission: {permission}")

    # ---------------------------------------------------------------------
    # Helper validation
    # ---------------------------------------------------------------------
    def _ensure_product(self, product_id: int) -> Product:
        product = self.db.get(Product, product_id)
        if not product or product.tenant_id != self.user.tenant_id:
            raise ValueError("Product not found or tenant mismatch")
        return product

    def _ensure_variant(self, variant_id: Optional[int], product_id: int) -> Optional[ProductVariant]:
        if variant_id is None:
            return None
        variant = self.db.get(ProductVariant, variant_id)
        if not variant or variant.product_id != product_id or variant.tenant_id != self.user.tenant_id:
            raise ValueError("Variant does not belong to product/tenant")
        return variant

    # ---------------------------------------------------------------------
    # CRUD API operations
    # ---------------------------------------------------------------------
    def _stock_in_batch(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product_id: int,
        variant_id: Optional[int],
        batch_number: str,
        manufacturing_date: Optional[datetime.date],
        expiry_date: Optional[datetime.date],
        unit_cost: Optional[Decimal],
        quantity: Decimal,
        require_unit_cost: bool,
        commit: bool,
        notes: str,
    ) -> ProductBatch:
        self._check_permission(permissions.BATCHES_WRITE)
        if self.user is not None:
            if getattr(self.user, "tenant_id", None) is None:
                raise ForbiddenException("Access denied: tenant context required")
            if tenant_id != self.user.tenant_id:
                raise PermissionError("Tenant mismatch")
            store_id = self._resolve_authorized_store(
                tenant_id,
                store_id,
                permission=permissions.BATCHES_WRITE,
                cross_store_msg="Access denied: cannot write batch for another store",
            )
        product = self._ensure_product(product_id)
        self._ensure_variant(variant_id, product_id)

        if not getattr(product, "track_batch", False):
            raise ValueError("Cannot create ProductBatch directly when product.track_batch is False")
        if variant_id is not None:
            raise ValueError("Variant-bound batch creation must use variant-aware allocation paths")
        if quantity <= 0:
            raise ValueError("quantity must be greater than 0 to maintain synchronized Inventory")
        if unit_cost is not None and unit_cost < Decimal("1.00"):
            raise ValueError("unit_cost must be at least 1.00")
        if require_unit_cost and unit_cost is None:
            raise ValueError("unit_cost must be at least 1.00")
        if expiry_date and manufacturing_date and expiry_date < manufacturing_date:
            raise ValueError("expiry_date cannot be earlier than manufacturing_date")

        if unit_cost is None:
            existing_batch = self.repo.get_by_number(
                tenant_id=tenant_id,
                store_id=store_id,
                product_id=product_id,
                variant_id=variant_id,
                batch_number=batch_number.strip(),
            )
            if existing_batch is None:
                raise ValueError("unit_cost must be at least 1.00 when creating a new batch")

        qty_dec = Decimal(str(quantity))
        if qty_dec <= Decimal("0"):
            raise ValueError("quantity must be greater than zero")

        # Omit expiry_date / unit_cost keys when None so StockInRequest's API-null validators
        # do not reject valid track_expiry=False or existing-batch restocks while InventoryService.stock_in()
        # continues enforcing track_expiry=True and unit_cost >= 1.00 business rules.
        stock_in_kwargs = {
            "store_id": store_id,
            "product_id": product_id,
            "quantity": qty_dec,
            "batch_number": batch_number,
            "notes": notes,
        }
        if expiry_date is not None:
            stock_in_kwargs["expiry_date"] = expiry_date
        if unit_cost is not None:
            stock_in_kwargs["unit_cost"] = unit_cost

        inv_svc = InventoryService(self.db)
        mv = inv_svc.stock_in(
            tenant_id=tenant_id,
            data=StockInRequest(**stock_in_kwargs),
            commit=commit,
            created_by=getattr(self.user, "id", None),
        )
        batch = self.repo.get_by_id(mv.batch_id)
        if manufacturing_date is not None and batch is not None and batch.manufacturing_date is None:
            batch.manufacturing_date = manufacturing_date
            if commit:
                self.db.commit()
                self.db.refresh(batch)
            else:
                self.db.flush()
        return batch

    def create(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product_id: int,
        variant_id: Optional[int] = None,
        batch_number: str,
        manufacturing_date: Optional[datetime.date] = None,
        expiry_date: Optional[datetime.date] = None,
        unit_cost: Decimal,
        quantity: Decimal,
    ) -> ProductBatch:
        return self._stock_in_batch(
            tenant_id=tenant_id,
            store_id=store_id,
            product_id=product_id,
            variant_id=variant_id,
            batch_number=batch_number,
            manufacturing_date=manufacturing_date,
            expiry_date=expiry_date,
            unit_cost=unit_cost,
            quantity=quantity,
            require_unit_cost=True,
            commit=True,
            notes=f"ProductBatchService.create ({batch_number})",
        )

    def _get_authorized_batch(
        self,
        batch_id: int,
        *,
        permission: str,
        cross_store_msg: str,
    ) -> ProductBatch:
        self._check_permission(permission)
        if not self.user or getattr(self.user, "tenant_id", None) is None:
            raise ForbiddenException("Access denied: tenant context required")
        batch = self.repo.get_by_id(batch_id)
        if not batch or int(batch.tenant_id) != int(self.user.tenant_id):
            raise ValueError("Batch not found")
        self._resolve_authorized_store(
            batch.tenant_id,
            batch.store_id,
            permission=permission,
            cross_store_msg=cross_store_msg,
        )
        return batch

    def get(self, batch_id: int) -> ProductBatch:
        return self._get_authorized_batch(
            batch_id,
            permission=permissions.BATCHES_READ,
            cross_store_msg="Access denied: cannot access batch for another store",
        )

    def list(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product_id: Optional[int] = None,
        variant_id: Optional[int] = None,
        batch_number: Optional[str] = None,
        status: Optional[str] = None,
        offset: int = 0,
        limit: int = 100,
    ) -> List[ProductBatch]:
        resolved_store_id = self._resolve_authorized_read_store(tenant_id, store_id)
        batches = self.repo.list(
            tenant_id=tenant_id,
            store_id=resolved_store_id,
            product_id=product_id,
            variant_id=variant_id,
            batch_number=batch_number,
            offset=offset,
            limit=limit,
        )
        if status:
            batches = [b for b in batches if b.status == status.upper()]
        return batches

    def update(self, batch_id: int, update_data: dict) -> ProductBatch:
        batch = self._get_authorized_batch(
            batch_id,
            permission=permissions.BATCHES_WRITE,
            cross_store_msg="Access denied: cannot update batch for another store",
        )
        # Immutable fields protection
        immutable = {"tenant_id", "store_id", "product_id", "variant_id", "quantity", "remaining_quantity"}
        if any(k in immutable for k in update_data):
            raise ValueError("Attempt to modify immutable fields")
        if "expiry_date" in update_data and "manufacturing_date" in update_data:
            md = update_data.get("manufacturing_date")
            ed = update_data.get("expiry_date")
            if md and ed and ed < md:
                raise ValueError("expiry_date cannot be earlier than manufacturing_date")
        if "unit_cost" in update_data and update_data["unit_cost"] < 0:
            raise ValueError("unit_cost must be non‑negative")
        self.repo.update(batch, update_data)
        self.db.commit()
        return batch

    def deactivate(self, batch_id: int) -> None:
        batch = self._get_authorized_batch(
            batch_id,
            permission=permissions.BATCHES_WRITE,
            cross_store_msg="Access denied: cannot deactivate batch for another store",
        )
        if batch.remaining_quantity > 0:
            raise ValueError("Cannot deactivate batch with remaining stock")
        batch.is_active = False
        self.db.commit()

    def get_or_create_by_number(
        self,
        *,
        tenant_id: int,
        store_id: int,
        product_id: int,
        variant_id: Optional[int] = None,
        batch_number: str,
        manufacturing_date: Optional[datetime.date] = None,
        expiry_date: Optional[datetime.date] = None,
        unit_cost: Optional[Decimal] = None,
        quantity: Decimal,
    ) -> ProductBatch:
        return self._stock_in_batch(
            tenant_id=tenant_id,
            store_id=store_id,
            product_id=product_id,
            variant_id=variant_id,
            batch_number=batch_number,
            manufacturing_date=manufacturing_date,
            expiry_date=expiry_date,
            unit_cost=unit_cost,
            quantity=quantity,
            require_unit_cost=False,
            commit=False,
            notes=f"ProductBatchService.get_or_create_by_number ({batch_number})",
        )

    def _resolve_authorized_store(
        self,
        tenant_id: int,
        store_id: int,
        *,
        permission: str,
        cross_store_msg: str,
    ) -> int:
        self._check_permission(permission)
        if not self.user or getattr(self.user, "tenant_id", None) is None:
            raise ForbiddenException("Access denied: tenant context required")
        if int(tenant_id) != int(self.user.tenant_id):
            raise ForbiddenException("Access denied: tenant mismatch")
        return int(
            resolve_authorized_store_id(
                self.db,
                self.user,
                store_id,
                allow_tenant_default=False,
                require_active=False,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg=cross_store_msg,
                not_found_msg=f"Store with ID {store_id} not found",
                use_header_fallback=False,
            )
        )

    def _resolve_authorized_read_store(self, tenant_id: int, store_id: int) -> int:
        return self._resolve_authorized_store(
            tenant_id,
            store_id,
            permission=permissions.BATCHES_READ,
            cross_store_msg="Access denied: cannot access batch expiry for another store",
        )

    def _query_expiry_batches(self, *, tenant_id: int, store_id: int, date_conditions: tuple):
        resolved_store_id = self._resolve_authorized_read_store(tenant_id, store_id)
        stmt = (
            select(ProductBatch)
            .join(Product, ProductBatch.product_id == Product.id)
            .where(
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
                Product.track_batch.is_(True),
                ProductBatch.tenant_id == tenant_id,
                ProductBatch.store_id == resolved_store_id,
                ProductBatch.is_active.is_(True),
                ProductBatch.remaining_quantity > 0,
                ProductBatch.expiry_date.is_not(None),
                *date_conditions,
            )
            .order_by(ProductBatch.expiry_date.asc(), ProductBatch.id.asc())
        )
        return self.db.execute(stmt).scalars().all()

    def expired(self, *, tenant_id: int, store_id: int) -> List[ProductBatch]:
        today = datetime.date.today()
        return self._query_expiry_batches(
            tenant_id=tenant_id,
            store_id=store_id,
            date_conditions=(ProductBatch.expiry_date < today,),
        )

    def near_expiry(self, *, tenant_id: int, store_id: int, days: int = 30) -> List[ProductBatch]:
        if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > 365:
            raise ValueError("days must be an integer between 1 and 365")
        today = datetime.date.today()
        horizon = today + datetime.timedelta(days=days)
        return self._query_expiry_batches(
            tenant_id=tenant_id,
            store_id=store_id,
            date_conditions=(
                ProductBatch.expiry_date >= today,
                ProductBatch.expiry_date <= horizon,
            ),
        )
