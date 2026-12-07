from decimal import Decimal
from typing import Optional
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session, joinedload

from app.models.category import Category
from app.models.product import Product
from app.repositories.product_repo import ProductRepository
from app.utils.pagination import escape_like


class CategoryRepository:

    def __init__(self, db: Session):
        self.db = db

    def create(
        self,
        tenant_id: int,
        name: str,
        description: str | None = None,
        parent_id: int | None = None,
        is_active: bool = True,
    ) -> Category:

        category = Category(
            tenant_id=tenant_id,
            name=name,
            description=description,
            parent_id=parent_id,
            is_active=is_active,
        )

        self.db.add(category)
        self.db.commit()
        self.db.refresh(category)

        return category

    def _build_filter_query(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        root_only: bool = False,
        subcategories_only: bool = False,
        parent_id: Optional[int] = None,
    ):
        query = self.db.query(Category).filter(Category.tenant_id == tenant_id)

        if search and search.strip():
            escaped = escape_like(search.strip())
            pattern = f"%{escaped}%"
            query = query.filter(
                or_(
                    Category.name.ilike(pattern, escape="\\"),
                    Category.description.ilike(pattern, escape="\\"),
                )
            )

        if is_active is not None:
            query = query.filter(Category.is_active == is_active)

        if root_only:
            query = query.filter(Category.parent_id.is_(None))
        elif subcategories_only:
            query = query.filter(Category.parent_id.isnot(None))

        if parent_id is not None and not root_only:
            query = query.filter(Category.parent_id == parent_id)

        return query

    @staticmethod
    def _apply_sort(query, sort_by: Optional[str] = None, default: str = "newest"):
        eff = sort_by or default
        if eff == "oldest":
            return query.order_by(Category.id.asc())
        if eff == "name_asc":
            return query.order_by(func.lower(Category.name).asc(), Category.id.asc())
        if eff == "name_desc":
            return query.order_by(func.lower(Category.name).desc(), Category.id.desc())
        return query.order_by(Category.id.desc())

    def get_all(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        root_only: bool = False,
        subcategories_only: bool = False,
        parent_id: Optional[int] = None,
        sort_by: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> list[Category]:
        query = self._build_filter_query(
            tenant_id=tenant_id,
            search=search,
            is_active=is_active,
            root_only=root_only,
            subcategories_only=subcategories_only,
            parent_id=parent_id,
        )
        query = self._apply_sort(query, sort_by=sort_by, default="newest")

        if page is not None or page_size is not None:
            eff_page = page if (page is not None and page >= 1) else 1
            eff_size = page_size if (page_size is not None and page_size >= 1) else 20
            query = query.offset((eff_page - 1) * eff_size).limit(eff_size)

        return query.all()

    def count(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        root_only: bool = False,
        subcategories_only: bool = False,
        parent_id: Optional[int] = None,
    ) -> int:
        return self._build_filter_query(
            tenant_id=tenant_id,
            search=search,
            is_active=is_active,
            root_only=root_only,
            subcategories_only=subcategories_only,
            parent_id=parent_id,
        ).count()

    def get_counts(
        self,
        tenant_id: int,
        *,
        parent_id: Optional[int] = None,
    ) -> dict[str, int]:
        from app.utils.pagination import count_boolean_flag

        if parent_id is not None:
            return count_boolean_flag(
                self.db,
                Category,
                tenant_id,
                Category.is_active,
                extra_filters=[Category.parent_id == parent_id],
            )

        row = (
            self.db.query(
                func.count(Category.id).label("total"),
                func.count(case((Category.is_active.is_(True), 1))).label("active"),
                func.count(case((Category.is_active.is_(False), 1))).label("inactive"),
                func.count(case((Category.parent_id.is_(None), 1))).label("categories_count"),
                func.count(case((Category.parent_id.isnot(None), 1))).label("subcategories_count"),
            )
            .filter(Category.tenant_id == tenant_id)
            .one()
        )
        return {
            "total": int(row.total or 0),
            "active": int(row.active or 0),
            "inactive": int(row.inactive or 0),
            "categories_count": int(row.categories_count or 0),
            "subcategories_count": int(row.subcategories_count or 0),
        }

    def get_product_counts_by_category(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> dict[int, int]:
        query = (
            self.db.query(Product.category_id, func.count(Product.id))
            .filter(
                Product.tenant_id == tenant_id,
                Product.category_id.isnot(None),
            )
        )
        if store_id is not None:
            scope_filter = ProductRepository(self.db)._store_product_scope_filter(
                tenant_id, store_id, in_store_only=in_store_only
            )
            query = query.filter(scope_filter)
        return {cat_id: int(cnt) for cat_id, cnt in query.group_by(Product.category_id).all()}

    def get_subcategory_counts_by_parent(self, tenant_id: int) -> dict[int, int]:
        rows = (
            self.db.query(Category.parent_id, func.count(Category.id))
            .filter(
                Category.tenant_id == tenant_id,
                Category.parent_id.isnot(None),
            )
            .group_by(Category.parent_id)
            .all()
        )
        return {parent_id: int(cnt) for parent_id, cnt in rows}

    def get_descendant_category_ids(self, tenant_id: int, root_id: int) -> list[int]:
        return ProductRepository.get_category_descendant_ids(self.db, tenant_id, root_id)

    def get_by_id(
        self,
        tenant_id: int,
        category_id: int,
    ) -> Category | None:

        return (
            self.db.query(Category)
            .filter(
                Category.id == category_id,
                Category.tenant_id == tenant_id,
            )
            .first()
        )

    def get_by_name(
        self,
        tenant_id: int,
        name: str,
    ) -> Category | None:
        if not name:
            return None
        return (
            self.db.query(Category)
            .filter(
                Category.tenant_id == tenant_id,
                func.lower(Category.name) == func.lower(name.strip()),
            )
            .first()
        )    

    def update(
        self,
        category: Category,
        name: str | None = None,
        description: str | None = None,
        parent_id: int | None = None,
        is_active: bool | None = None,
        update_parent_id: bool = False,
        update_description: bool = False,
    ) -> Category:

        if name is not None:
            category.name = name

        if update_description:
            category.description = description
        elif description is not None:
            category.description = description

        if update_parent_id:
            category.parent_id = parent_id
        elif parent_id is not None:
            category.parent_id = parent_id

        if is_active is not None:
            category.is_active = is_active

        self.db.commit()
        self.db.refresh(category)

        return category

    def delete(self, category: Category) -> None:
        self.db.delete(category)
        self.db.commit()

    def get_subcategories(
        self,
        tenant_id: int,
        category_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        sort_by: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> tuple[list[Category], int]:
        query = self._build_filter_query(
            tenant_id=tenant_id,
            search=search,
            is_active=is_active,
            root_only=False,
            parent_id=category_id,
        )
        total = query.count()
        query = self._apply_sort(query, sort_by=sort_by, default="name_asc")

        if page is not None or page_size is not None:
            eff_page = page if (page is not None and page >= 1) else 1
            eff_size = page_size if (page_size is not None and page_size >= 1) else 20
            query = query.offset((eff_page - 1) * eff_size).limit(eff_size)

        return query.all(), total

    def set_active_status(
        self,
        category: Category,
        is_active: bool,
    ) -> Category:
        category.is_active = is_active
        self.db.commit()
        self.db.refresh(category)
        return category

    def set_active_status_bulk(
        self,
        tenant_id: int,
        category_ids: list[int],
        is_active: bool,
    ) -> None:
        if not category_ids:
            return
        (
            self.db.query(Category)
            .filter(
                Category.tenant_id == tenant_id,
                Category.id.in_(category_ids),
            )
            .update({"is_active": is_active}, synchronize_session=False)
        )
        self.db.commit()

    def get_products_by_category(
        self,
        tenant_id: int,
        category_id: int,
        category_ids: Optional[list[int]] = None,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        brand: Optional[str] = None,
        stock_status: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> tuple[list[Product], int]:
        product_repo = ProductRepository(self.db)
        target_ids = category_ids if category_ids is not None else [category_id]

        query = (
            self.db.query(Product)
            .options(joinedload(Product.category).joinedload(Category.parent))
            .filter(Product.tenant_id == tenant_id)
        )

        if store_id is not None:
            scope_filter = product_repo._store_product_scope_filter(
                tenant_id, store_id, in_store_only=in_store_only
            )
            query = query.filter(scope_filter)

        if is_active is not None:
            query = query.filter(Product.is_active == is_active)

        query = product_repo.apply_product_catalog_filters(
            query,
            tenant_id=tenant_id,
            category_ids=target_ids,
            brand=brand,
            stock_status=stock_status,
            min_price=min_price,
            max_price=max_price,
            sort_by=sort_by,
            search=search,
            store_id=store_id,
            default_sort="name_asc",
        )

        total = query.count()
        products = (
            query.offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        return products, total
