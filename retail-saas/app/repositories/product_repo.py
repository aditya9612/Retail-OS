from datetime import date
from decimal import Decimal
from typing import List, Optional, Tuple

from sqlalchemy import and_, case, distinct, exists, func, or_
from sqlalchemy.orm import Session, aliased, joinedload, selectinload

from app.models.category import Category
from app.models.inventory import Inventory
from app.models.product import Product, ProductImage
from app.models.product_variant import ProductVariant
from app.utils.pagination import escape_like


class ProductRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_by_id(
        self,
        product_id: int,
        tenant_id: int,
    ) -> Optional[Product]:
        return (
            self.db.query(Product)
            .options(
                selectinload(Product.images),
                selectinload(Product.variant_list),
                joinedload(Product.category).joinedload(Category.parent),
            )
            .filter(
                Product.id == product_id,
                Product.tenant_id == tenant_id,
            )
            .first()
        )

    def get_by_sku(
        self,
        sku: str,
        tenant_id: int,
    ) -> Optional[Product]:
        return (
            self.db.query(Product)
            .options(
                selectinload(Product.images),
                joinedload(Product.category).joinedload(Category.parent),
            )
            .filter(
                func.upper(Product.sku) == sku.strip().upper(),
                Product.tenant_id == tenant_id,
            )
            .first()
        )

    def get_by_barcode_with_variant(
        self,
        barcode: str,
        tenant_id: int,
    ) -> tuple[Optional[Product], Optional[ProductVariant]]:
        b = barcode.strip()
        # 1. Search in Product table
        product = (
            self.db.query(Product)
            .options(
                selectinload(Product.images),
                selectinload(Product.variant_list),
                joinedload(Product.category).joinedload(Category.parent),
            )
            .filter(
                Product.barcode == b,
                Product.tenant_id == tenant_id,
            )
            .first()
        )
        if product:
            return product, None

        # 2. Search in ProductVariant table for barcode scanning at POS
        variant = (
            self.db.query(ProductVariant)
            .filter(
                ProductVariant.barcode == b,
                ProductVariant.tenant_id == tenant_id,
            )
            .first()
        )
        if variant and variant.product_id:
            parent_product = (
                self.db.query(Product)
                .options(
                    selectinload(Product.images),
                    selectinload(Product.variant_list),
                    joinedload(Product.category).joinedload(Category.parent),
                )
                .filter(
                    Product.id == variant.product_id,
                    Product.tenant_id == tenant_id,
                )
                .first()
            )
            if parent_product:
                return parent_product, variant

        return None, None

    def get_by_barcode(
        self,
        barcode: str,
        tenant_id: int,
    ) -> Optional[Product]:
        product, _ = self.get_by_barcode_with_variant(barcode, tenant_id)
        return product

    def _build_search_query(
        self,
        tenant_id: int,
        query: str,
        include_inactive: bool = True,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        in_stock_only: bool = False,
    ):
        q = query.strip()
        conditions = [
            Product.name.ilike(f"%{q}%"),
            Product.sku.ilike(f"%{q}%"),
            Product.brand.ilike(f"%{q}%"),
            Product.barcode.ilike(f"%{q}%"),
            Product.variant_list.any(ProductVariant.barcode.ilike(f"%{q}%")),
            Product.variant_list.any(ProductVariant.sku.ilike(f"%{q}%")),
        ]

        if q.isdigit():
            # Prefix or exact match for HSN code to avoid matching irrelevant codes
            conditions.append(Product.hsn_code.like(f"{q}%"))
        else:
            conditions.append(Product.hsn_code.ilike(f"%{q}%"))

        query_obj = (
            self.db.query(Product)
            .options(
                selectinload(Product.images),
                selectinload(Product.variant_list),
                joinedload(Product.category).joinedload(Category.parent),
            )
            .filter(
                Product.tenant_id == tenant_id,
                or_(*conditions),
            )
        )

        if store_id is not None:
            query_obj = query_obj.filter(
                self._store_product_scope_filter(tenant_id, store_id, in_store_only=in_store_only)
            )

        if not include_inactive:
            from datetime import date
            today = date.today()
            query_obj = query_obj.filter(
                Product.is_active.is_(True),
                or_(
                    Product.track_expiry.is_(False),
                    Product.track_batch.is_(True),
                    Product.expiry_date.is_(None),
                    Product.expiry_date >= today,
                ),
            )

        return (
            query_obj
            .distinct()
        )

    def search_products(
        self,
        tenant_id: int,
        query: str,
        skip: int = 0,
        limit: int = 20,
        include_inactive: bool = True,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> List[Product]:
        return (
            self._build_search_query(
                tenant_id,
                query,
                include_inactive=include_inactive,
                store_id=store_id,
                in_store_only=in_store_only,
            )
            .offset(skip)
            .limit(limit)
            .all()
        )

    def search_products_with_meta(
        self,
        tenant_id: int,
        query: str,
        skip: int = 0,
        limit: int = 20,
        include_inactive: bool = True,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> Tuple[List[Product], int, dict[str, int]]:
        q_obj = self._build_search_query(
            tenant_id,
            query,
            include_inactive=include_inactive,
            store_id=store_id,
            in_store_only=in_store_only,
        )
        total = q_obj.count()
        items = q_obj.offset(skip).limit(limit).all()
        counts = self.get_product_counts(tenant_id, store_id=store_id, in_store_only=in_store_only)
        return items, total, counts

    def _store_product_scope_filter(
        self,
        tenant_id: int,
        store_id: int,
        in_store_only: bool = False,
    ):
        """Include products stocked in the target store (or unstocked globally unless in_store_only=True)."""
        has_in_store = exists().where(
            Inventory.tenant_id == tenant_id,
            Inventory.product_id == Product.id,
            Inventory.store_id == store_id,
            Inventory.batch_id.is_(None),
        )
        if in_store_only:
            return has_in_store
        has_any_inv = exists().where(
            Inventory.tenant_id == tenant_id,
            Inventory.product_id == Product.id,
            Inventory.batch_id.is_(None),
        )
        return or_(has_in_store, ~has_any_inv)

    def get_product_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> dict[str, int]:
        """Return product status and stock status counts (store-scoped when store_id is set)."""
        today = date.today()
        not_expired_expr = or_(
            Product.track_expiry.is_(False),
            Product.track_batch.is_(True),
            Product.expiry_date.is_(None),
            Product.expiry_date >= today,
        )
        active_non_expired_expr = Product.is_active.is_(True) & not_expired_expr
        expired_active_expr = (
            Product.is_active.is_(True)
            & Product.track_expiry.is_(True)
            & Product.track_batch.is_(False)
            & Product.expiry_date.isnot(None)
            & (Product.expiry_date < today)
        )
        inactive_expr = or_(Product.is_active.is_(False), Product.is_active.is_(None))

        if store_id is not None:
            inv_sub = (
                self.db.query(
                    Inventory.product_id,
                    func.coalesce(func.sum(Inventory.quantity), 0).label("store_qty"),
                )
                .filter(
                    Inventory.tenant_id == tenant_id,
                    Inventory.store_id == store_id,
                    Inventory.batch_id.is_(None),
                )
                .group_by(Inventory.product_id)
                .subquery()
            )
            qty_col = func.coalesce(inv_sub.c.store_qty, 0)
            row = (
                self.db.query(
                    func.count(Product.id).label("total"),
                    func.count(case((active_non_expired_expr, 1))).label("active"),
                    func.count(case((inactive_expr, 1))).label("inactive"),
                    func.count(case((expired_active_expr, 1))).label("expired"),
                    func.count(case((active_non_expired_expr & (qty_col > Product.min_stock_alert), 1))).label("in_stock"),
                    func.count(case((active_non_expired_expr & (qty_col <= 0), 1))).label("out_of_stock"),
                    func.count(case((active_non_expired_expr & and_(qty_col > 0, qty_col <= Product.min_stock_alert), 1))).label("low_stock"),
                )
                .outerjoin(inv_sub, Product.id == inv_sub.c.product_id)
                .filter(
                    Product.tenant_id == tenant_id,
                    self._store_product_scope_filter(tenant_id, store_id, in_store_only=in_store_only),
                )
                .one()
            )
        else:
            inv_sub = (
                self.db.query(
                    Inventory.product_id,
                    func.coalesce(func.sum(Inventory.quantity), 0).label("total_qty"),
                )
                .filter(Inventory.tenant_id == tenant_id)
                .group_by(Inventory.product_id)
                .subquery()
            )
            qty_col = func.coalesce(inv_sub.c.total_qty, 0)
            row = (
                self.db.query(
                    func.count(Product.id).label("total"),
                    func.count(case((active_non_expired_expr, 1))).label("active"),
                    func.count(case((inactive_expr, 1))).label("inactive"),
                    func.count(case((expired_active_expr, 1))).label("expired"),
                    func.count(case((active_non_expired_expr & (qty_col > Product.min_stock_alert), 1))).label("in_stock"),
                    func.count(case((active_non_expired_expr & (qty_col <= 0), 1))).label("out_of_stock"),
                    func.count(case((active_non_expired_expr & and_(qty_col > 0, qty_col <= Product.min_stock_alert), 1))).label("low_stock"),
                )
                .outerjoin(inv_sub, Product.id == inv_sub.c.product_id)
                .filter(Product.tenant_id == tenant_id)
                .one()
            )
        return {
            "total": int(row.total or 0),
            "active": int(row.active or 0),
            "inactive": int(row.inactive or 0),
            "expired": int(row.expired or 0),
            "in_stock": int(row.in_stock or 0),
            "out_of_stock": int(row.out_of_stock or 0),
            "low_stock": int(row.low_stock or 0),
        }

    def apply_product_catalog_filters(
        self,
        query,
        *,
        tenant_id: int,
        category_id: Optional[int] = None,
        category_ids: Optional[List[int]] = None,
        brand: Optional[str] = None,
        stock_status: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: Optional[str] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
        in_stock_only: bool = False,
        default_sort: str = "created_desc",
    ):
        if search and search.strip():
            s = search.strip()
            escaped_s = escape_like(s)
            search_conditions = [
                Product.name.ilike(f"%{escaped_s}%", escape="\\"),
                Product.sku.ilike(f"%{escaped_s}%", escape="\\"),
                Product.barcode.ilike(f"%{escaped_s}%", escape="\\"),
                Product.brand.ilike(f"%{escaped_s}%", escape="\\"),
            ]
            if s.isdigit():
                search_conditions.append(Product.hsn_code.like(f"{s}%"))
            query = query.filter(or_(*search_conditions))

        if category_ids is not None:
            query = query.filter(Product.category_id.in_(category_ids))
        elif category_id is not None:
            query = query.filter(Product.category_id == category_id)

        if brand and brand.strip():
            escaped_brand = escape_like(brand.strip())
            query = query.filter(Product.brand.ilike(f"%{escaped_brand}%", escape="\\"))

        if stock_status or in_stock_only:
            ss = stock_status.strip().lower() if stock_status else None
            if store_id is not None:
                inv_sub = (
                    self.db.query(
                        Inventory.product_id,
                        func.coalesce(func.sum(Inventory.quantity), 0).label("store_qty"),
                    )
                    .filter(
                        Inventory.tenant_id == tenant_id,
                        Inventory.store_id == store_id,
                        Inventory.batch_id.is_(None),
                    )
                    .group_by(Inventory.product_id)
                    .subquery()
                )
                qty_col = func.coalesce(inv_sub.c.store_qty, 0)
                query = query.outerjoin(inv_sub, Product.id == inv_sub.c.product_id)
                if in_stock_only and not ss:
                    query = query.filter(qty_col > 0)
                elif ss == "in_stock":
                    query = query.filter(qty_col > 0 if in_stock_only else qty_col > Product.min_stock_alert)
                elif ss == "low_stock":
                    query = query.filter(qty_col > 0, qty_col <= Product.min_stock_alert)
                elif ss == "out_of_stock":
                    query = query.filter(qty_col <= 0)
            else:
                if in_stock_only and not ss:
                    query = query.filter(Product.stock_status.in_(["in_stock", "low_stock"]))
                elif ss:
                    query = query.filter(Product.stock_status == ss)

        if min_price is not None:
            query = query.filter(Product.selling_price >= min_price)

        if max_price is not None:
            query = query.filter(Product.selling_price <= max_price)

        eff_sort = sort_by or default_sort
        if eff_sort == "name_asc":
            query = query.order_by(Product.name.asc())
        elif eff_sort == "name_desc":
            query = query.order_by(Product.name.desc())
        elif eff_sort == "price_asc":
            query = query.order_by(Product.selling_price.asc())
        elif eff_sort == "price_desc":
            query = query.order_by(Product.selling_price.desc())
        elif eff_sort == "created_asc":
            query = query.order_by(Product.id.asc())
        else:
            query = query.order_by(Product.id.desc())

        return query

    def get_store_stock_map(
        self,
        tenant_id: int,
        store_id: int,
        product_ids: List[int],
    ) -> dict[int, Decimal]:
        if not product_ids:
            return {}
        rows = (
            self.db.query(
                Inventory.product_id,
                func.coalesce(func.sum(Inventory.quantity), Decimal("0.0000")),
            )
            .filter(
                Inventory.tenant_id == tenant_id,
                Inventory.store_id == store_id,
                Inventory.product_id.in_(product_ids),
            )
            .group_by(Inventory.product_id)
            .all()
        )
        return {pid: Decimal(str(qty or 0)) for pid, qty in rows}

    @staticmethod
    def get_category_descendant_ids(db: Session, tenant_id: int, root_id: int) -> List[int]:
        """Collect root_id and all nested descendant category IDs for a tenant."""
        rows = (
            db.query(Category.id, Category.parent_id)
            .filter(Category.tenant_id == tenant_id)
            .all()
        )
        children_map: dict[int, list[int]] = {}
        for cid, pid in rows:
            if pid is not None:
                children_map.setdefault(pid, []).append(cid)

        collected: list[int] = []
        seen: set[int] = set()
        stack: list[int] = [root_id]
        while stack:
            curr = stack.pop()
            if curr in seen:
                continue
            seen.add(curr)
            collected.append(curr)
            stack.extend(children_map.get(curr, []))
        return collected

    def _build_list_products_query(
        self,
        tenant_id: int,
        include_inactive: bool = False,
        category_id: Optional[int] = None,
        include_subcategories: bool = True,
        brand: Optional[str] = None,
        stock_status: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: Optional[str] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        in_stock_only: bool = False,
    ):
        query = (
            self.db.query(Product)
            .options(
                selectinload(Product.images),
                joinedload(Product.category).joinedload(Category.parent),
            )
            .filter(Product.tenant_id == tenant_id)
        )

        if store_id is not None:
            query = query.filter(
                self._store_product_scope_filter(tenant_id, store_id, in_store_only=in_store_only)
            )

        if not include_inactive:
            from datetime import date
            today = date.today()
            query = query.filter(
                Product.is_active.is_(True),
                or_(
                    Product.track_expiry.is_(False),
                    Product.track_batch.is_(True),
                    Product.expiry_date.is_(None),
                    Product.expiry_date >= today,
                ),
            )

        cat_ids: Optional[List[int]] = None
        if category_id is not None:
            cat_ids = (
                self.get_category_descendant_ids(self.db, tenant_id, category_id)
                if include_subcategories
                else [category_id]
            )

        return self.apply_product_catalog_filters(
            query,
            tenant_id=tenant_id,
            category_ids=cat_ids,
            brand=brand,
            stock_status=stock_status,
            min_price=min_price,
            max_price=max_price,
            sort_by=sort_by,
            search=search,
            store_id=store_id,
            in_stock_only=in_stock_only,
            default_sort="created_desc",
        )

    def list_products(
        self,
        tenant_id: int,
        skip: int = 0,
        limit: int = 20,
        include_inactive: bool = False,
        category_id: Optional[int] = None,
        include_subcategories: bool = True,
        brand: Optional[str] = None,
        stock_status: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: Optional[str] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        in_stock_only: bool = False,
    ) -> List[Product]:
        return (
            self._build_list_products_query(
                tenant_id=tenant_id,
                include_inactive=include_inactive,
                category_id=category_id,
                include_subcategories=include_subcategories,
                brand=brand,
                stock_status=stock_status,
                min_price=min_price,
                max_price=max_price,
                sort_by=sort_by,
                search=search,
                store_id=store_id,
                in_store_only=in_store_only,
                in_stock_only=in_stock_only,
            )
            .offset(skip)
            .limit(limit)
            .all()
        )

    def list_products_with_meta(
        self,
        tenant_id: int,
        skip: int = 0,
        limit: int = 20,
        include_inactive: bool = False,
        category_id: Optional[int] = None,
        include_subcategories: bool = True,
        brand: Optional[str] = None,
        stock_status: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: Optional[str] = None,
        search: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        in_stock_only: bool = False,
    ) -> Tuple[List[Product], int, dict[str, int]]:
        q_obj = self._build_list_products_query(
            tenant_id=tenant_id,
            include_inactive=include_inactive,
            category_id=category_id,
            include_subcategories=include_subcategories,
            brand=brand,
            stock_status=stock_status,
            min_price=min_price,
            max_price=max_price,
            sort_by=sort_by,
            search=search,
            store_id=store_id,
            in_store_only=in_store_only,
            in_stock_only=in_stock_only,
        )
        total = q_obj.count()
        items = q_obj.offset(skip).limit(limit).all()
        counts = self.get_product_counts(tenant_id, store_id=store_id, in_store_only=in_store_only)
        return items, total, counts

    def list_low_stock(
        self,
        tenant_id: int,
        store_id: int,
        threshold: int = 10,
    ) -> List[Tuple[Product, int]]:
        from sqlalchemy import cast, Integer as SqlInteger
        inv_any = aliased(Inventory)
        # Outer join Inventory so that products with 0 quantity also appear in low-stock (excluding items stocked only elsewhere)
        rows = (
            self.db.query(Product, func.coalesce(Inventory.quantity, 0))
            .options(
                selectinload(Product.images),
                joinedload(Product.category),
            )
            .outerjoin(
                Inventory,
                (Product.id == Inventory.product_id)
                & (Inventory.store_id == store_id)
                & Inventory.batch_id.is_(None),
            )
            .filter(
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
                or_(
                    Inventory.id.isnot(None),
                    ~exists().where(
                        inv_any.tenant_id == tenant_id,
                        inv_any.product_id == Product.id,
                        inv_any.batch_id.is_(None),
                    ),
                ),
                or_(
                    Inventory.id.is_(None),
                    Inventory.quantity <= threshold,
                    Inventory.quantity <= Product.min_stock_alert,
                ),
            )
            .order_by(func.coalesce(Inventory.quantity, 0).asc(), Product.id.asc())
            .all()
        )
        return [(p, Decimal(str(qty or 0))) for p, qty in rows]

    def list_expiring_soon(
        self,
        tenant_id: int,
        store_id: int,
        days: int = 30,
    ) -> List[Product]:
        from datetime import date, timedelta
        from sqlalchemy.orm import aliased
        from app.models.product_batch import ProductBatch

        inv_any = aliased(Inventory)
        today = date.today()
        cutoff_date = today + timedelta(days=days)

        # 1. Direct product expiry
        direct_exp = (
            self.db.query(Product)
            .options(
                selectinload(Product.images),
                joinedload(Product.category),
            )
            .outerjoin(
                Inventory,
                (Product.id == Inventory.product_id)
                & (Inventory.store_id == store_id)
                & Inventory.batch_id.is_(None),
            )
            .filter(
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
                Product.track_batch.is_(False),
                Product.track_expiry.is_(True),
                Product.expiry_date.isnot(None),
                Product.expiry_date >= today,
                Product.expiry_date <= cutoff_date,
                or_(
                    Inventory.id.isnot(None),
                    ~exists().where(inv_any.tenant_id == tenant_id, inv_any.product_id == Product.id),
                ),
            )
            .all()
        )
        found_ids = {p.id for p in direct_exp}

        # 2. Batch-based expiry in the store
        batch_exp = (
            self.db.query(Product)
            .options(
                selectinload(Product.images),
                joinedload(Product.category),
            )
            .join(ProductBatch, Product.id == ProductBatch.product_id)
            .filter(
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
                Product.track_batch.is_(True),
                ProductBatch.tenant_id == tenant_id,
                ProductBatch.store_id == store_id,
                ProductBatch.is_active.is_(True),
                ProductBatch.remaining_quantity > 0,
                ProductBatch.expiry_date.isnot(None),
                ProductBatch.expiry_date >= today,
                ProductBatch.expiry_date <= cutoff_date,
                Product.id.notin_(found_ids) if found_ids else True,
            )
            .distinct()
            .all()
        )

        return direct_exp + batch_exp

    def has_transactions(self, product_id: int) -> bool:
        """Check if product has any sales, purchase, stock movements, or order records preventing hard delete."""
        from app.models.sale import SaleItem
        from app.models.invoice_item import InvoiceItem
        from app.models.purchase_order import PurchaseOrderItem
        from app.models.store_transfer_item import StoreTransferItem
        from app.models.grn import GRNItem
        from app.models.inventory import StockMovement
        from app.models.order_item import OrderItem
        from app.models.invoice_item_return import InvoiceItemReturn
        from app.models.order_return import OrderReturnItem
        from app.models.purchase_order_return import PurchaseOrderReturnItem

        for model in (
            SaleItem,
            InvoiceItem,
            PurchaseOrderItem,
            StoreTransferItem,
            GRNItem,
            StockMovement,
            OrderItem,
            InvoiceItemReturn,
            OrderReturnItem,
            PurchaseOrderReturnItem,
        ):
            try:
                if self.db.query(model.id).filter(model.product_id == product_id).first() is not None:
                    return True
            except Exception:
                continue
        return False

    def get_catalog_summary(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
    ) -> dict:
        from datetime import date, timedelta
        from app.models.category import Category

        # 1. Total, active, inactive, missing barcodes (scoped to store when store_id is set)
        base_query = self.db.query(Product).filter(Product.tenant_id == tenant_id)
        if store_id is not None:
            base_query = base_query.filter(self._store_product_scope_filter(tenant_id, store_id))
        total_products = base_query.count()
        active_products = base_query.filter(Product.is_active.is_(True)).count()
        inactive_products = total_products - active_products
        missing_barcodes_count = base_query.filter(
            or_(Product.barcode.is_(None), Product.barcode == "")
        ).count()

        # 2. Inventory Valuation
        val_query = (
            self.db.query(
                func.coalesce(func.sum(Inventory.quantity * Product.cost_price), 0),
                func.coalesce(func.sum(Inventory.quantity * Product.selling_price), 0),
            )
            .join(Product, Inventory.product_id == Product.id)
            .filter(Product.tenant_id == tenant_id, Inventory.batch_id.is_(None))
        )
        if store_id is not None:
            val_query = val_query.filter(Inventory.store_id == store_id)
        total_cost_val, total_retail_val = val_query.first() or (Decimal("0"), Decimal("0"))

        # 3. Stock counts
        inv_subquery = self.db.query(
            Inventory.product_id,
            func.coalesce(func.sum(Inventory.quantity), 0).label("tot_qty"),
        ).filter(Inventory.tenant_id == tenant_id, Inventory.batch_id.is_(None))
        if store_id is not None:
            inv_subquery = inv_subquery.filter(Inventory.store_id == store_id)
        inv_sub = inv_subquery.group_by(Inventory.product_id).subquery()

        active_prods_query = (
            self.db.query(
                Product.id,
                Product.min_stock_alert,
                func.coalesce(inv_sub.c.tot_qty, 0).label("stock"),
            )
            .outerjoin(inv_sub, Product.id == inv_sub.c.product_id)
            .filter(Product.tenant_id == tenant_id, Product.is_active.is_(True))
        )
        if store_id is not None:
            active_prods_query = active_prods_query.filter(self._store_product_scope_filter(tenant_id, store_id))
        active_prods = active_prods_query.all()

        out_of_stock_count = 0
        low_stock_count = 0
        for p_id, alert, stock in active_prods:
            if stock <= 0:
                out_of_stock_count += 1
            elif stock <= alert:
                low_stock_count += 1

        # 4. Expiring soon (within 30 days, including expiring today)
        from app.models.product_batch import ProductBatch

        today = date.today()
        cutoff_date = today + timedelta(days=30)
        batch_exp_conditions = [
            ProductBatch.tenant_id == tenant_id,
            ProductBatch.product_id == Product.id,
            ProductBatch.is_active.is_(True),
            ProductBatch.remaining_quantity > 0,
            ProductBatch.expiry_date.isnot(None),
            ProductBatch.expiry_date >= today,
            ProductBatch.expiry_date <= cutoff_date,
        ]
        if store_id is not None:
            batch_exp_conditions.append(ProductBatch.store_id == store_id)

        expiring_soon_count = int(
            self.db.query(func.count(distinct(Product.id)))
            .filter(
                Product.tenant_id == tenant_id,
                Product.is_active.is_(True),
                self._store_product_scope_filter(tenant_id, store_id) if store_id is not None else True,
                or_(
                    and_(
                        Product.track_batch.is_(False),
                        Product.track_expiry.is_(True),
                        Product.expiry_date.isnot(None),
                        Product.expiry_date >= today,
                        Product.expiry_date <= cutoff_date,
                    ),
                    and_(
                        Product.track_batch.is_(True),
                        exists().where(*batch_exp_conditions),
                    ),
                ),
            )
            .scalar()
            or 0
        )

        # 5. Category breakdown
        cat_query = (
            self.db.query(
                Product.category_id,
                func.count(Product.id).label("count"),
            )
            .filter(Product.tenant_id == tenant_id, Product.is_active.is_(True))
        )
        if store_id is not None:
            cat_query = cat_query.filter(self._store_product_scope_filter(tenant_id, store_id))
        cat_counts = cat_query.group_by(Product.category_id).all()
        all_cats = {
            c.id: c.name
            for c in self.db.query(Category).filter(Category.tenant_id == tenant_id).all()
        }
        category_breakdown = [
            {
                "category_id": cid,
                "category_name": all_cats.get(cid, "Uncategorized" if cid is None else f"Category {cid}"),
                "product_count": cnt,
            }
            for cid, cnt in cat_counts
        ]

        return {
            "total_products": total_products,
            "active_products": active_products,
            "inactive_products": inactive_products,
            "total_inventory_cost_value": Decimal(str(total_cost_val)),
            "total_inventory_retail_value": Decimal(str(total_retail_val)),
            "out_of_stock_count": out_of_stock_count,
            "low_stock_count": low_stock_count,
            "expiring_soon_count": expiring_soon_count,
            "missing_barcodes_count": missing_barcodes_count,
            "category_breakdown": category_breakdown,
        }

    def create(self, product: Product) -> Product:
        self.db.add(product)
        self.db.flush()
        return product

    def update(self, product: Product) -> Product:
        self.db.commit()
        self.db.refresh(product)
        return product

    def delete(self, product: Product) -> None:
        self.db.query(ProductImage).filter(ProductImage.product_id == product.id).delete()
        self.db.query(Inventory).filter(Inventory.product_id == product.id).delete()
        self.db.delete(product)
        self.db.commit()


    # Product Variant Repository Methods
    def get_variant_by_id(
        self,
        variant_id: int,
        tenant_id: int,
    ) -> Optional[ProductVariant]:
        return (
            self.db.query(ProductVariant)
            .options(joinedload(ProductVariant.product))
            .filter(
                ProductVariant.id == variant_id,
                ProductVariant.tenant_id == tenant_id,
            )
            .first()
        )

    def get_variant_by_sku(
        self,
        sku: str,
        tenant_id: int,
    ) -> Optional[ProductVariant]:
        return (
            self.db.query(ProductVariant)
            .options(joinedload(ProductVariant.product))
            .filter(
                ProductVariant.sku == sku,
                ProductVariant.tenant_id == tenant_id,
            )
            .first()
        )

    def get_variant_by_barcode(
        self,
        barcode: str,
        tenant_id: int,
    ) -> Optional[ProductVariant]:
        return (
            self.db.query(ProductVariant)
            .options(joinedload(ProductVariant.product))
            .filter(
                ProductVariant.barcode == barcode,
                ProductVariant.tenant_id == tenant_id,
            )
            .first()
        )

    def is_sku_taken(
        self,
        sku: str,
        tenant_id: int,
        exclude_product_id: Optional[int] = None,
        exclude_variant_id: Optional[int] = None,
    ) -> bool:
        if not sku:
            return False
        # Check Product table
        p_query = self.db.query(Product.id).filter(
            Product.tenant_id == tenant_id,
            Product.sku == sku,
        )
        if exclude_product_id:
            p_query = p_query.filter(Product.id != exclude_product_id)
        if p_query.first() is not None:
            return True

        # Check ProductVariant table
        v_query = self.db.query(ProductVariant.id).filter(
            ProductVariant.tenant_id == tenant_id,
            ProductVariant.sku == sku,
        )
        if exclude_variant_id:
            v_query = v_query.filter(ProductVariant.id != exclude_variant_id)
        if v_query.first() is not None:
            return True

        return False

    def is_barcode_taken(
        self,
        barcode: Optional[str],
        tenant_id: int,
        exclude_product_id: Optional[int] = None,
        exclude_variant_id: Optional[int] = None,
    ) -> bool:
        if not barcode:
            return False
        # Check Product table
        p_query = self.db.query(Product.id).filter(
            Product.tenant_id == tenant_id,
            Product.barcode == barcode,
        )
        if exclude_product_id:
            p_query = p_query.filter(Product.id != exclude_product_id)
        if p_query.first() is not None:
            return True

        # Check ProductVariant table
        v_query = self.db.query(ProductVariant.id).filter(
            ProductVariant.tenant_id == tenant_id,
            ProductVariant.barcode == barcode,
        )
        if exclude_variant_id:
            v_query = v_query.filter(ProductVariant.id != exclude_variant_id)
        if v_query.first() is not None:
            return True

        return False

    def create_variant(self, variant: ProductVariant) -> ProductVariant:
        self.db.add(variant)
        self.db.flush()
        return variant

    def update_variant(self, variant: ProductVariant) -> ProductVariant:
        self.db.commit()
        self.db.refresh(variant)
        return variant

    def has_variant_transactions(self, variant_id: int) -> bool:
        """Check if variant has any invoice, order, or batch records preventing hard delete."""
        from app.models.invoice_item import InvoiceItem
        from app.models.order_item import OrderItem
        from app.models.product_batch import ProductBatch

        for model in (InvoiceItem, OrderItem, ProductBatch):
            if self.db.query(model.id).filter(model.variant_id == variant_id).first() is not None:
                return True
        return False

    def delete_variant(self, variant: ProductVariant) -> None:
        self.db.delete(variant)
        self.db.commit()

    def _build_variants_query(
        self,
        tenant_id: int,
        product_id: Optional[int] = None,
        search: Optional[str] = None,
        sku: Optional[str] = None,
        barcode: Optional[str] = None,
        size: Optional[str] = None,
        color: Optional[str] = None,
        is_active: Optional[bool] = None,
        has_barcode: Optional[bool] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        with_product_options: bool = False,
    ):
        query = self.db.query(ProductVariant).join(
            Product, ProductVariant.product_id == Product.id
        )
        if with_product_options:
            query = query.options(joinedload(ProductVariant.product))

        query = query.filter(
            ProductVariant.tenant_id == tenant_id,
            Product.tenant_id == tenant_id,
        )

        if store_id is not None:
            query = query.filter(
                self._store_product_scope_filter(tenant_id, store_id, in_store_only=in_store_only)
            )

        if product_id is not None:
            query = query.filter(ProductVariant.product_id == product_id)

        if sku and sku.strip():
            query = query.filter(func.lower(ProductVariant.sku) == sku.strip().lower())

        if barcode and barcode.strip():
            query = query.filter(ProductVariant.barcode == barcode.strip())

        if is_active is not None:
            query = query.filter(ProductVariant.is_active.is_(is_active))

        if has_barcode is True:
            query = query.filter(
                ProductVariant.barcode.isnot(None),
                ProductVariant.barcode != "",
            )
        elif has_barcode is False:
            query = query.filter(
                or_(ProductVariant.barcode.is_(None), ProductVariant.barcode == "")
            )

        if size and size.strip():
            query = query.filter(func.lower(ProductVariant.size) == size.strip().lower())

        if color and color.strip():
            query = query.filter(func.lower(ProductVariant.color) == color.strip().lower())

        effective_price = func.coalesce(ProductVariant.selling_price, Product.selling_price)
        if min_price is not None:
            query = query.filter(effective_price >= min_price)
        if max_price is not None:
            query = query.filter(effective_price <= max_price)

        if search and search.strip():
            escaped = escape_like(search.strip())
            search_pattern = f"%{escaped}%"
            query = query.filter(
                or_(
                    ProductVariant.variant_name.ilike(search_pattern, escape="\\"),
                    ProductVariant.sku.ilike(search_pattern, escape="\\"),
                    ProductVariant.barcode.ilike(search_pattern, escape="\\"),
                    Product.name.ilike(search_pattern, escape="\\"),
                )
            )

        return query

    def list_all_variants(
        self,
        tenant_id: int,
        product_id: Optional[int] = None,
        search: Optional[str] = None,
        sku: Optional[str] = None,
        barcode: Optional[str] = None,
        size: Optional[str] = None,
        color: Optional[str] = None,
        is_active: Optional[bool] = None,
        has_barcode: Optional[bool] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: Optional[str] = None,
        skip: int = 0,
        limit: int = 20,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> List[ProductVariant]:
        query = self._build_variants_query(
            tenant_id=tenant_id,
            product_id=product_id,
            search=search,
            sku=sku,
            barcode=barcode,
            size=size,
            color=color,
            is_active=is_active,
            has_barcode=has_barcode,
            min_price=min_price,
            max_price=max_price,
            store_id=store_id,
            in_store_only=in_store_only,
            with_product_options=True,
        )

        effective_price = func.coalesce(ProductVariant.selling_price, Product.selling_price)
        if sort_by == "oldest":
            query = query.order_by(ProductVariant.id.asc())
        elif sort_by == "name_asc":
            query = query.order_by(func.lower(ProductVariant.variant_name).asc(), ProductVariant.id.asc())
        elif sort_by == "name_desc":
            query = query.order_by(func.lower(ProductVariant.variant_name).desc(), ProductVariant.id.desc())
        elif sort_by == "sku_asc":
            query = query.order_by(func.lower(ProductVariant.sku).asc(), ProductVariant.id.asc())
        elif sort_by == "price_asc":
            query = query.order_by(effective_price.asc(), ProductVariant.id.asc())
        elif sort_by == "price_desc":
            query = query.order_by(effective_price.desc(), ProductVariant.id.desc())
        else:
            query = query.order_by(ProductVariant.id.desc())

        return query.offset(skip).limit(limit).all()

    def count_all_variants(
        self,
        tenant_id: int,
        product_id: Optional[int] = None,
        search: Optional[str] = None,
        sku: Optional[str] = None,
        barcode: Optional[str] = None,
        size: Optional[str] = None,
        color: Optional[str] = None,
        is_active: Optional[bool] = None,
        has_barcode: Optional[bool] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> int:
        return self._build_variants_query(
            tenant_id=tenant_id,
            product_id=product_id,
            search=search,
            sku=sku,
            barcode=barcode,
            size=size,
            color=color,
            is_active=is_active,
            has_barcode=has_barcode,
            min_price=min_price,
            max_price=max_price,
            store_id=store_id,
            in_store_only=in_store_only,
            with_product_options=False,
        ).count()
