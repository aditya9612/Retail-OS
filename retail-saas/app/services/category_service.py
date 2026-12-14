import csv
from datetime import datetime
from decimal import Decimal
from io import BytesIO, StringIO
import re
from typing import Any, Optional
from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.constants.default_categories import (
    DEFAULT_CATEGORY_TEMPLATES,
    DEFAULT_CATEGORY_TEMPLATE_ORDER,
)
from app.core.exceptions import AppException, ConflictException, ForbiddenException, NotFoundException
from app.core.security import (
    enforce_single_store_access,
    is_tenant_wide_authorized,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.category import Category
from app.models.product import Product
from app.repositories.category_repo import CategoryRepository
from app.repositories.product_repo import ProductRepository
from app.schemas.category import (
    CategoryBulkImportItem,
    CategoryBulkImportRequest,
    CategoryCreate,
    CategoryTemplateType,
    CategoryUpdate,
    SubcategoryCreate,
    SubcategoryUpdate,
)
from app.services.excel_export_service import ExcelExportService
from app.utils.pagination import compute_total_pages


class CategoryService:

    def __init__(self, db: Session):
        self.db = db
        self.repository = CategoryRepository(db)

    @staticmethod
    def _slugify(name: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
        return slug[:240] if slug else "category"

    def _resolve_unique_slug(
        self,
        tenant_id: int,
        name: str,
        *,
        explicit_slug: Optional[str] = None,
        store_id: Optional[int] = None,
        exclude_id: Optional[int] = None,
    ) -> str:
        if explicit_slug is not None:
            existing = self.repository.get_by_slug(
                tenant_id=tenant_id,
                slug=explicit_slug,
                store_id=store_id,
                exclude_id=exclude_id,
            )
            if existing:
                raise ConflictException(f"Category with slug '{explicit_slug}' already exists")
            return explicit_slug

        base = self._slugify(name)
        candidate = base
        suffix = 2
        while self.repository.get_by_slug(
            tenant_id=tenant_id,
            slug=candidate,
            store_id=store_id,
            exclude_id=exclude_id,
        ):
            candidate = f"{base}-{suffix}"
            suffix += 1
        return candidate

    def _enforce_category_read_access(
        self,
        category: Category,
        *,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Optional[int]:
        effective_store_id = (
            resolve_effective_store_id(
                self.db,
                user,
                store_id,
                cross_store_msg="Access denied: cannot view category for another store",
            )
            if user is not None
            else store_id
        )
        if effective_store_id is not None and category.store_id is not None and category.store_id != effective_store_id:
            if user is not None:
                enforce_single_store_access(
                    self.db,
                    user,
                    category.store_id,
                    active_store_id=store_id,
                    cross_store_msg="Access denied: category belongs to another store",
                    not_found_msg="Category not found",
                )
            else:
                raise NotFoundException("Category not found")
        return effective_store_id

    def _enforce_category_write_access(
        self,
        category: Category,
        *,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> None:
        if user is None:
            if store_id is not None and category.store_id is not None and category.store_id != store_id:
                raise NotFoundException("Category not found")
            return

        if category.store_id is None:
            if not is_tenant_wide_authorized(user, self.db):
                raise ForbiddenException("Only Store Owner or Tenant Admin can modify tenant-wide categories")
            return

        enforce_single_store_access(
            self.db,
            user,
            category.store_id,
            active_store_id=store_id,
            cross_store_msg="Access denied: category belongs to another store",
            not_found_msg="Category not found",
        )

    def create_category(
        self,
        tenant_id: int,
        data: CategoryCreate,
        *,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Category:
        requested_store_id = store_id if store_id is not None else getattr(data, "store_id", None)
        if user is not None:
            effective_store_id = resolve_authorized_store_id(
                self.db,
                user,
                requested_store_id,
                allow_tenant_default=False,
                allow_unscoped_if_tenant_wide=True,
                missing_store_msg="Access denied: user has no assigned store",
                cross_store_msg="Access denied: cannot create category for another store",
            )
        else:
            effective_store_id = requested_store_id

        if data.parent_id is not None:
            parent = self.repository.get_by_id(
                tenant_id=tenant_id,
                category_id=data.parent_id,
            )
            if not parent:
                raise NotFoundException("Parent category not found")
            self._enforce_category_read_access(parent, user=user, store_id=effective_store_id)
            if parent.store_id is not None:
                if effective_store_id is None:
                    effective_store_id = parent.store_id
                elif effective_store_id != parent.store_id:
                    raise ConflictException("Subcategory store_id must match parent category store_id")

        # Sibling-level uniqueness: same name allowed under different parent categories or stores
        if self.repository.get_by_sibling_name(
            tenant_id=tenant_id,
            name=data.name,
            parent_id=data.parent_id,
            store_id=effective_store_id,
        ):
            raise ConflictException(f"Category with name '{data.name.strip()}' already exists")

        resolved_slug = self._resolve_unique_slug(
            tenant_id=tenant_id,
            name=data.name,
            explicit_slug=getattr(data, "slug", None),
            store_id=effective_store_id,
        )

        try:
            return self.repository.create(
                tenant_id=tenant_id,
                name=data.name,
                description=data.description,
                parent_id=data.parent_id,
                is_active=getattr(data, "is_active", True),
                store_id=effective_store_id,
                slug=resolved_slug,
                display_order=getattr(data, "display_order", 0) or 0,
                image_url=getattr(data, "image_url", None),
            )
        except IntegrityError:
            self.db.rollback()
            raise ConflictException("Category could not be created due to database conflict")

    def create_subcategory(
        self,
        tenant_id: int,
        parent_category_id: int,
        data: SubcategoryCreate,
        *,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Category:
        parent = self.repository.get_by_id(
            tenant_id=tenant_id,
            category_id=parent_category_id,
        )
        if not parent:
            raise NotFoundException("Parent category not found")

        payload = CategoryCreate(
            name=data.name,
            description=data.description,
            is_active=data.is_active,
            parent_id=parent_category_id,
            store_id=getattr(data, "store_id", None),
            slug=getattr(data, "slug", None),
            display_order=getattr(data, "display_order", 0),
            image_url=getattr(data, "image_url", None),
        )
        created = self.create_category(
            tenant_id=tenant_id,
            data=payload,
            user=user,
            store_id=store_id,
        )
        return self._enrich_category_items(
            tenant_id=tenant_id,
            items=[created],
            store_id=created.store_id,
            fixed_parent_name=parent.name,
        )[0]

    @staticmethod
    def _clean_search(search: Optional[str]) -> Optional[str]:
        if search is None:
            return None
        s = search.strip()
        if not s:
            return None
        if len(s) > 100:
            raise AppException(
                detail="Search query cannot exceed 100 characters",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        if not re.sub(r"[%_\s\\]", "", s):
            raise AppException(
                detail="Search query cannot consist only of wildcard characters",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        return s

    def _enrich_category_items(
        self,
        tenant_id: int,
        items: list[Category],
        *,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        fixed_parent_name: Optional[str] = None,
    ) -> list[Category]:
        if not items:
            return items

        prod_counts = self.repository.get_product_counts_by_category(
            tenant_id=tenant_id,
            store_id=store_id,
            in_store_only=in_store_only,
        )
        sub_counts = self.repository.get_subcategory_counts_by_parent(
            tenant_id=tenant_id,
            store_id=store_id,
        )

        parent_map: dict[int, str] = {}
        if fixed_parent_name is None:
            parent_ids = {c.parent_id for c in items if c.parent_id is not None}
            if parent_ids:
                parent_rows = (
                    self.db.query(Category.id, Category.name)
                    .filter(
                        Category.tenant_id == tenant_id,
                        Category.id.in_(parent_ids),
                    )
                    .all()
                )
                parent_map = {pid: pname for pid, pname in parent_rows}

        for cat in items:
            if fixed_parent_name is not None:
                cat.parent_name = fixed_parent_name
            elif cat.parent_id is not None:
                cat.parent_name = parent_map.get(cat.parent_id)
            else:
                cat.parent_name = None
            cat.product_count = prod_counts.get(cat.id, 0)
            cat.subcategory_count = sub_counts.get(cat.id, 0)
            if getattr(cat, "display_order", None) is None:
                cat.display_order = 0

        return items

    @staticmethod
    def _validate_hierarchy_filters(
        root_only: bool,
        subcategories_only: bool,
        parent_id: Optional[int],
    ) -> None:
        if root_only and subcategories_only:
            raise AppException(
                detail="Cannot combine root_only=true with subcategories_only=true",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        if root_only and parent_id is not None:
            raise AppException(
                detail="Cannot combine root_only=true with parent_id filter",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

    def list_categories(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        root_only: bool = False,
        subcategories_only: bool = False,
        parent_id: Optional[int] = None,
        sort_by: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> tuple[list[Category], int, dict[str, int]]:
        self._validate_hierarchy_filters(root_only, subcategories_only, parent_id)

        cleaned_search = self._clean_search(search)
        items = self.repository.get_all(
            tenant_id=tenant_id,
            search=cleaned_search,
            is_active=is_active,
            root_only=root_only,
            subcategories_only=subcategories_only,
            parent_id=parent_id,
            sort_by=sort_by,
            page=page,
            page_size=page_size,
            store_id=store_id,
        )
        self._enrich_category_items(
            tenant_id=tenant_id,
            items=items,
            store_id=store_id,
            in_store_only=in_store_only,
        )
        total = self.repository.count(
            tenant_id=tenant_id,
            search=cleaned_search,
            is_active=is_active,
            root_only=root_only,
            subcategories_only=subcategories_only,
            parent_id=parent_id,
            store_id=store_id,
        )
        counts = self.repository.get_counts(
            tenant_id=tenant_id,
            search=cleaned_search,
            root_only=root_only,
            subcategories_only=subcategories_only,
            parent_id=parent_id,
            store_id=store_id,
        )
        return items, total, counts

    def get_category(
        self,
        tenant_id: int,
        category_id: int,
        *,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        user: Optional[Any] = None,
    ) -> Category:
        category = self.repository.get_by_id(
            tenant_id=tenant_id,
            category_id=category_id,
        )
        if not category:
            raise NotFoundException("Category not found")

        effective_store_id = self._enforce_category_read_access(
            category,
            user=user,
            store_id=store_id,
        )

        return self._enrich_category_items(
            tenant_id=tenant_id,
            items=[category],
            store_id=effective_store_id,
            in_store_only=in_store_only,
        )[0]

    def get_subcategory(
        self,
        tenant_id: int,
        parent_category_id: int,
        subcategory_id: int,
        *,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        user: Optional[Any] = None,
    ) -> Category:
        parent = self.repository.get_by_id(tenant_id=tenant_id, category_id=parent_category_id)
        if not parent:
            raise NotFoundException("Parent category not found")

        sub = self.repository.get_by_id(tenant_id=tenant_id, category_id=subcategory_id)
        if not sub or sub.parent_id != parent_category_id:
            raise NotFoundException("Subcategory not found")

        effective_store_id = self._enforce_category_read_access(
            sub,
            user=user,
            store_id=store_id,
        )
        return self._enrich_category_items(
            tenant_id=tenant_id,
            items=[sub],
            store_id=effective_store_id,
            in_store_only=in_store_only,
            fixed_parent_name=parent.name,
        )[0]

    def get_category_details(
        self,
        tenant_id: int,
        category_id: int,
        *,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        user: Optional[Any] = None,
    ) -> Category:
        return self.get_category(
            tenant_id,
            category_id,
            store_id=store_id,
            in_store_only=in_store_only,
            user=user,
        )

    def update_category(
        self,
        tenant_id: int,
        category_id: int,
        data: CategoryUpdate,
        *,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
        cascade: bool = False,
    ) -> Category:
        category = self.repository.get_by_id(
            tenant_id=tenant_id,
            category_id=category_id,
        )
        if not category:
            raise NotFoundException("Category not found")

        self._enforce_category_write_access(category, user=user, store_id=store_id)

        update_parent_id = "parent_id" in data.model_fields_set
        update_description = "description" in data.model_fields_set
        update_store_id = "store_id" in data.model_fields_set
        update_slug = "slug" in data.model_fields_set
        update_image_url = "image_url" in data.model_fields_set

        target_store_id = category.store_id
        if update_store_id:
            new_store_id = data.store_id
            if user is not None:
                if new_store_id is not None:
                    target_store_id = resolve_authorized_store_id(
                        self.db,
                        user,
                        new_store_id,
                        allow_tenant_default=False,
                        missing_store_msg="Access denied: user has no assigned store",
                        cross_store_msg="Access denied: cannot assign category to another store",
                    )
                elif not is_tenant_wide_authorized(user, self.db):
                    raise ForbiddenException("Only Store Owner or Tenant Admin can make a category tenant-wide")
                else:
                    target_store_id = None
            else:
                target_store_id = new_store_id

        target_parent_id = data.parent_id if update_parent_id else category.parent_id

        if update_parent_id and data.parent_id is not None:
            if data.parent_id == category_id:
                raise AppException(
                    detail="Category cannot be its own parent",
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )
            parent = self.repository.get_by_id(
                tenant_id=tenant_id,
                category_id=data.parent_id,
            )
            if not parent:
                raise NotFoundException("Parent category not found")
            self._enforce_category_read_access(parent, user=user, store_id=target_store_id)
            if parent.store_id is not None and target_store_id != parent.store_id:
                if not update_store_id and target_store_id is None:
                    target_store_id = parent.store_id
                    update_store_id = True
                elif target_store_id != parent.store_id:
                    raise ConflictException("Subcategory store_id must match parent category store_id")

            # Circular reference check: ensure parent is not a descendant of category_id
            curr = parent
            visited = {category_id}
            while curr is not None and curr.parent_id is not None:
                if curr.parent_id in visited:
                    raise AppException(
                        detail="Category cannot have a descendant as its parent (circular reference detected)",
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    )
                visited.add(curr.id)
                curr = self.repository.get_by_id(
                    tenant_id=tenant_id,
                    category_id=curr.parent_id,
                )

        if data.name is not None or update_parent_id or update_store_id:
            check_name = data.name if data.name is not None else category.name
            existing = self.repository.get_by_sibling_name(
                tenant_id=tenant_id,
                name=check_name,
                parent_id=target_parent_id,
                store_id=target_store_id,
                exclude_id=category_id,
            )
            if existing:
                raise ConflictException(f"Category with name '{check_name.strip()}' already exists")

        resolved_slug = None
        if update_slug:
            if data.slug is not None:
                resolved_slug = self._resolve_unique_slug(
                    tenant_id=tenant_id,
                    name=data.name or category.name,
                    explicit_slug=data.slug,
                    store_id=target_store_id,
                    exclude_id=category_id,
                )
            else:
                resolved_slug = None

        try:
            updated = self.repository.update(
                category=category,
                name=data.name,
                description=data.description,
                parent_id=data.parent_id,
                is_active=getattr(data, "is_active", None),
                store_id=target_store_id,
                slug=resolved_slug,
                display_order=getattr(data, "display_order", None),
                image_url=getattr(data, "image_url", None),
                update_parent_id=update_parent_id,
                update_description=update_description,
                update_store_id=update_store_id,
                update_slug=update_slug,
                update_image_url=update_image_url,
            )
            if cascade and "is_active" in data.model_fields_set and data.is_active is not None:
                ids = self.repository.get_descendant_category_ids(tenant_id, category_id)
                self.repository.set_active_status_bulk(tenant_id, ids, data.is_active)
                self.db.refresh(updated)
            return self._enrich_category_items(tenant_id=tenant_id, items=[updated], store_id=store_id)[0]
        except IntegrityError:
            self.db.rollback()
            raise ConflictException("Category update conflict")

    def update_subcategory(
        self,
        tenant_id: int,
        parent_category_id: int,
        subcategory_id: int,
        data: SubcategoryUpdate,
        *,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
        cascade: bool = False,
    ) -> Category:
        parent = self.repository.get_by_id(tenant_id=tenant_id, category_id=parent_category_id)
        if not parent:
            raise NotFoundException("Parent category not found")
        sub = self.repository.get_by_id(tenant_id=tenant_id, category_id=subcategory_id)
        if not sub or sub.parent_id != parent_category_id:
            raise NotFoundException("Subcategory not found")

        return self.update_category(
            tenant_id=tenant_id,
            category_id=subcategory_id,
            data=data,
            user=user,
            store_id=store_id,
            cascade=cascade,
        )

    def delete_category(
        self,
        tenant_id: int,
        category_id: int,
        reassign_to_category_id: Optional[int] = None,
        *,
        reassign_subcategories_to_id: Optional[int] = None,
        cascade_subcategories: bool = False,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> dict:
        category = self.repository.get_by_id(
            tenant_id=tenant_id,
            category_id=category_id,
        )
        if not category:
            raise NotFoundException("Category not found")

        self._enforce_category_write_access(category, user=user, store_id=store_id)

        if cascade_subcategories and reassign_subcategories_to_id is not None:
            raise AppException(
                detail="Cannot combine cascade_subcategories=true with reassign_subcategories_to_id",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        subtree_ids = (
            self.repository.get_descendant_category_ids(tenant_id, category_id)
            if cascade_subcategories
            else [category_id]
        )

        if reassign_to_category_id is not None:
            if reassign_to_category_id == category_id or reassign_to_category_id in subtree_ids:
                raise AppException(
                    detail="Cannot reassign products to the category being deleted",
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )
            target_cat = self.repository.get_by_id(
                tenant_id=tenant_id,
                category_id=reassign_to_category_id,
            )
            if not target_cat:
                raise NotFoundException("Target reassignment category not found")
            if not target_cat.is_active:
                raise ConflictException("Cannot reassign products to an inactive category")

        # Check for child subcategories before mutating products
        child_count = (
            self.db.query(Category)
            .filter(
                Category.tenant_id == tenant_id,
                Category.parent_id == category_id,
            )
            .count()
        )
        if child_count > 0:
            if reassign_subcategories_to_id is not None:
                if reassign_subcategories_to_id == category_id:
                    raise AppException(
                        detail="Cannot reassign subcategories to the category being deleted",
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    )
                sub_target = self.repository.get_by_id(
                    tenant_id=tenant_id,
                    category_id=reassign_subcategories_to_id,
                )
                if not sub_target:
                    raise NotFoundException("Target subcategory parent not found")
                if not sub_target.is_active:
                    raise ConflictException("Cannot move subcategories to an inactive parent category")
                descendants = set(self.repository.get_descendant_category_ids(tenant_id, category_id))
                if reassign_subcategories_to_id in descendants:
                    raise AppException(
                        detail="Cannot move subcategories to a descendant category (circular reference)",
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    )
            elif not cascade_subcategories:
                raise ConflictException(
                    f"Cannot delete category: {child_count} subcategory(ies) are associated with it"
                )

        # Check or reassign associated products cleanly
        product_count = (
            self.db.query(Product)
            .filter(
                Product.tenant_id == tenant_id,
                Product.category_id.in_(subtree_ids),
            )
            .count()
        )
        if product_count > 0:
            if reassign_to_category_id is not None:
                (
                    self.db.query(Product)
                    .filter(
                        Product.tenant_id == tenant_id,
                        Product.category_id.in_(subtree_ids),
                    )
                    .update(
                        {"category_id": reassign_to_category_id},
                        synchronize_session=False,
                    )
                )
            else:
                raise ConflictException(
                    f"Cannot delete category: {product_count} product(s) are associated with it"
                )

        if child_count > 0 and reassign_subcategories_to_id is not None:
            (
                self.db.query(Category)
                .filter(
                    Category.tenant_id == tenant_id,
                    Category.parent_id == category_id,
                )
                .update(
                    {"parent_id": reassign_subcategories_to_id},
                    synchronize_session=False,
                )
            )
            self.db.flush()

        try:
            if cascade_subcategories and len(subtree_ids) > 1:
                for del_id in reversed(subtree_ids):
                    obj = self.repository.get_by_id(tenant_id=tenant_id, category_id=del_id)
                    if obj is not None:
                        self.db.delete(obj)
                        self.db.flush()
                self.db.commit()
            else:
                self.repository.delete(category)
            return {"id": category_id}
        except IntegrityError:
            self.db.rollback()
            raise ConflictException(
                "Cannot delete category due to database constraints"
            )
        except Exception as exc:
            self.db.rollback()
            raise ConflictException(
                f"Cannot delete category: {str(exc)}"
            )

    def delete_subcategory(
        self,
        tenant_id: int,
        parent_category_id: int,
        subcategory_id: int,
        reassign_to_category_id: Optional[int] = None,
        *,
        reassign_subcategories_to_id: Optional[int] = None,
        cascade_subcategories: bool = False,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> dict:
        parent = self.repository.get_by_id(tenant_id=tenant_id, category_id=parent_category_id)
        if not parent:
            raise NotFoundException("Parent category not found")
        sub = self.repository.get_by_id(tenant_id=tenant_id, category_id=subcategory_id)
        if not sub or sub.parent_id != parent_category_id:
            raise NotFoundException("Subcategory not found")

        return self.delete_category(
            tenant_id=tenant_id,
            category_id=subcategory_id,
            reassign_to_category_id=reassign_to_category_id,
            reassign_subcategories_to_id=reassign_subcategories_to_id,
            cascade_subcategories=cascade_subcategories,
            user=user,
            store_id=store_id,
        )

    @classmethod
    def _filter_tree_nodes(
        cls,
        nodes: list[dict],
        *,
        is_active: Optional[bool],
        search_lower: Optional[str],
    ) -> list[dict]:
        # Step 1: filter by active state cleanly without promoting orphaned children
        if is_active is True:
            active_roots: list[dict] = []
            for node in nodes:
                if not node["is_active"]:
                    continue
                kept_children = cls._filter_tree_nodes(
                    node["children"], is_active=True, search_lower=None
                )
                active_roots.append({**node, "children": kept_children})
            step_nodes = active_roots
        elif is_active is False:
            inactive_roots: list[dict] = []

            def _collect_inactive(node_list: list[dict]) -> list[dict]:
                collected: list[dict] = []
                for n in node_list:
                    if not n["is_active"]:
                        kept_children = cls._filter_tree_nodes(
                            n["children"], is_active=False, search_lower=None
                        )
                        collected.append({**n, "children": kept_children})
                    else:
                        collected.extend(_collect_inactive(n["children"]))
                return collected

            inactive_roots = _collect_inactive(nodes)
            step_nodes = inactive_roots
        else:
            step_nodes = nodes

        # Step 2: filter by search preserving matching ancestor paths
        if not search_lower:
            return step_nodes

        def _search_prune(node: dict) -> Optional[dict]:
            name_hit = search_lower in (node["name"] or "").lower()
            desc_hit = search_lower in (node["description"] or "").lower()
            if name_hit or desc_hit:
                return node
            matched_children = []
            for ch in node["children"]:
                pruned = _search_prune(ch)
                if pruned is not None:
                    matched_children.append(pruned)
            if matched_children:
                return {**node, "children": matched_children}
            return None

        result: list[dict] = []
        for n in step_nodes:
            kept = _search_prune(n)
            if kept is not None:
                result.append(kept)
        return result

    @classmethod
    def _compute_tree_totals(cls, nodes: list[dict]) -> None:
        for node in nodes:
            if node["children"]:
                cls._compute_tree_totals(node["children"])
            child_sum = sum(ch["total_product_count"] for ch in node["children"])
            node["total_product_count"] = node["product_count"] + child_sum

    @classmethod
    def count_tree_breakdown(cls, nodes: list[dict]) -> tuple[int, int]:
        """Return (root_categories_count, subcategories_count) for a tree node list."""
        def _count_descendants(children: list[dict]) -> int:
            return sum(1 + _count_descendants(ch.get("children", [])) for ch in children)

        roots = len(nodes)
        subs = sum(_count_descendants(n.get("children", [])) for n in nodes)
        return roots, subs

    def get_category_tree(
        self,
        tenant_id: int,
        *,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        sort_by: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> list[dict]:
        cleaned_search = self._clean_search(search)
        categories = self.repository.get_all(
            tenant_id=tenant_id,
            sort_by=sort_by,
            store_id=store_id,
        )
        if not categories:
            return []

        prod_counts = self.repository.get_product_counts_by_category(
            tenant_id=tenant_id,
            store_id=store_id,
            in_store_only=in_store_only,
        )

        nodes: dict[int, dict] = {}
        for cat in categories:
            direct_count = prod_counts.get(cat.id, 0)
            nodes[cat.id] = {
                "id": cat.id,
                "tenant_id": cat.tenant_id,
                "store_id": cat.store_id,
                "parent_id": cat.parent_id,
                "name": cat.name,
                "slug": cat.slug,
                "is_active": cat.is_active,
                "description": cat.description,
                "display_order": cat.display_order or 0,
                "image_url": cat.image_url,
                "product_count": direct_count,
                "total_product_count": direct_count,
                "children": [],
                "created_at": cat.created_at,
                "updated_at": cat.updated_at,
            }

        root_nodes: list[dict] = []
        for cat in categories:
            node = nodes[cat.id]
            if cat.parent_id is not None and cat.parent_id in nodes:
                nodes[cat.parent_id]["children"].append(node)
            else:
                root_nodes.append(node)

        filtered = self._filter_tree_nodes(
            root_nodes,
            is_active=is_active,
            search_lower=cleaned_search.lower() if cleaned_search else None,
        )
        self._compute_tree_totals(filtered)
        return filtered

    def get_subcategories(
        self,
        tenant_id: int,
        category_id: int,
        *,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        sort_by: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        user: Optional[Any] = None,
    ) -> tuple[list[Category], int, dict[str, int]]:
        parent = self.repository.get_by_id(tenant_id=tenant_id, category_id=category_id)
        if not parent:
            raise NotFoundException("Category not found")

        effective_store_id = self._enforce_category_read_access(
            parent,
            user=user,
            store_id=store_id,
        )

        cleaned_search = self._clean_search(search)
        subcats, total = self.repository.get_subcategories(
            tenant_id=tenant_id,
            category_id=category_id,
            search=cleaned_search,
            is_active=is_active,
            sort_by=sort_by,
            page=page,
            page_size=page_size,
            store_id=effective_store_id,
        )
        self._enrich_category_items(
            tenant_id=tenant_id,
            items=subcats,
            store_id=effective_store_id,
            in_store_only=in_store_only,
            fixed_parent_name=parent.name,
        )
        counts = self.repository.get_counts(
            tenant_id=tenant_id,
            parent_id=category_id,
            store_id=effective_store_id,
        )
        return subcats, total, counts

    def get_category_summary(
        self,
        tenant_id: int,
        *,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> dict:
        counts = self.repository.get_counts(tenant_id=tenant_id, store_id=store_id)
        all_cats = self.repository.get_all(
            tenant_id=tenant_id,
            sort_by="name_asc",
            store_id=store_id,
        )
        self._enrich_category_items(
            tenant_id=tenant_id,
            items=all_cats,
            store_id=store_id,
            in_store_only=in_store_only,
        )
        empty_count = sum(1 for c in all_cats if c.product_count == 0)
        categorized_products = sum(c.product_count for c in all_cats)
        sorted_top = sorted(
            all_cats,
            key=lambda c: (-c.product_count, (c.name or "").lower()),
        )[:5]
        top_categories = [
            {
                "id": c.id,
                "store_id": c.store_id,
                "name": c.name,
                "slug": c.slug,
                "parent_id": c.parent_id,
                "parent_name": c.parent_name,
                "is_active": c.is_active,
                "display_order": c.display_order or 0,
                "image_url": c.image_url,
                "product_count": c.product_count,
                "subcategory_count": c.subcategory_count,
            }
            for c in sorted_top
        ]
        return {
            **counts,
            "empty_categories_count": empty_count,
            "categorized_products_count": categorized_products,
            "top_categories": top_categories,
        }

    def get_category_products(
        self,
        tenant_id: int,
        category_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        brand: Optional[str] = None,
        stock_status: Optional[str] = None,
        min_price: Optional[Decimal] = None,
        max_price: Optional[Decimal] = None,
        sort_by: Optional[str] = None,
        include_subcategories: bool = True,
        page: int = 1,
        page_size: int = 50,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        user: Optional[Any] = None,
    ) -> dict:
        if min_price is not None and max_price is not None and min_price > max_price:
            raise AppException(
                detail="min_price cannot be greater than max_price",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        category = self.repository.get_by_id(tenant_id=tenant_id, category_id=category_id)
        if not category:
            raise NotFoundException("Category not found")

        self._enforce_category_read_access(category, user=user, store_id=store_id)

        cleaned_search = self._clean_search(search)
        cleaned_brand = self._clean_search(brand)
        category_ids = (
            self.repository.get_descendant_category_ids(tenant_id, category_id)
            if include_subcategories
            else [category_id]
        )

        products, total = self.repository.get_products_by_category(
            tenant_id=tenant_id,
            category_id=category_id,
            category_ids=category_ids,
            search=cleaned_search,
            is_active=is_active,
            brand=cleaned_brand,
            stock_status=stock_status,
            min_price=min_price,
            max_price=max_price,
            sort_by=sort_by,
            page=page,
            page_size=page_size,
            store_id=store_id,
            in_store_only=in_store_only,
        )

        store_qty_map: dict[int, Decimal] = {}
        if store_id is not None and products:
            store_qty_map = ProductRepository(self.db).get_store_stock_map(
                tenant_id, store_id, [p.id for p in products]
            )

        serialized_items: list[dict] = []
        for p in products:
            if store_id is not None:
                avail = store_qty_map.get(p.id, Decimal("0.0000"))
                if avail <= 0:
                    eff_stock_status = "out_of_stock"
                elif avail <= (p.min_stock_alert or 0):
                    eff_stock_status = "low_stock"
                else:
                    eff_stock_status = "in_stock"
            else:
                avail = None
                eff_stock_status = p.stock_status

            serialized_items.append(
                {
                    "id": p.id,
                    "name": p.name,
                    "sku": p.sku,
                    "barcode": p.barcode,
                    "category_id": p.category_id,
                    "category_name": p.category.name if p.category else None,
                    "parent_category_id": p.parent_category_id,
                    "parent_category_name": p.parent_category_name,
                    "price": p.selling_price,
                    "selling_price": p.selling_price,
                    "cost_price": p.cost_price,
                    "is_active": p.is_active,
                    "stock_status": eff_stock_status,
                    "available_stock": avail,
                    "brand": p.brand,
                }
            )

        return {
            "success": True,
            "message": "Category products retrieved successfully",
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
            "category_id": category.id,
            "category_name": category.name,
            "include_subcategories": include_subcategories,
            "data": serialized_items,
        }

    def set_category_active(
        self,
        tenant_id: int,
        category_id: int,
        is_active: bool,
        *,
        cascade: bool = False,
        user: Optional[Any] = None,
        store_id: Optional[int] = None,
    ) -> Category:
        category = self.repository.get_by_id(tenant_id=tenant_id, category_id=category_id)
        if not category:
            raise NotFoundException("Category not found")

        self._enforce_category_write_access(category, user=user, store_id=store_id)

        if cascade:
            ids = self.repository.get_descendant_category_ids(tenant_id, category_id)
            self.repository.set_active_status_bulk(tenant_id, ids, is_active)
            self.db.refresh(category)
            updated = category
        else:
            updated = self.repository.set_active_status(category, is_active)

        return self._enrich_category_items(tenant_id=tenant_id, items=[updated], store_id=store_id)[0]

    def get_default_templates(
        self,
        *,
        tenant_id: Optional[int] = None,
        template: Optional[CategoryTemplateType] = None,
        search: Optional[str] = None,
    ) -> dict:
        cleaned_search = self._clean_search(search)
        search_lower = cleaned_search.lower() if cleaned_search else None

        existing_lower_names: set[str] = set()
        if tenant_id is not None:
            existing_lower_names = {
                name.strip().lower()
                for (name,) in self.db.query(Category.name)
                .filter(Category.tenant_id == tenant_id)
                .all()
                if name
            }

        items: list[dict] = []
        total_categories = 0

        keys = (
            [template.value]
            if template is not None and template != CategoryTemplateType.ALL
            else DEFAULT_CATEGORY_TEMPLATE_ORDER
        )

        for key in keys:
            tpl = DEFAULT_CATEGORY_TEMPLATES[key]
            roots = tpl["categories"]

            if search_lower:
                tpl_match = (
                    search_lower in key.lower()
                    or search_lower in tpl["label"].lower()
                    or search_lower in tpl["description"].lower()
                )
                cat_match = any(
                    search_lower in r["name"].lower()
                    or search_lower in r.get("description", "").lower()
                    or any(
                        search_lower in s["name"].lower()
                        or search_lower in s.get("description", "").lower()
                        for s in r.get("subcategories", [])
                    )
                    for r in roots
                )
                if not tpl_match and not cat_match:
                    continue

            root_count = len(roots)
            subcategory_count = sum(len(root.get("subcategories", [])) for root in roots)
            tpl_total = root_count + subcategory_count
            total_categories += tpl_total

            template_names = [
                r["name"].strip().lower() for r in roots
            ] + [
                s["name"].strip().lower()
                for r in roots
                for s in r.get("subcategories", [])
            ]
            seeded_count = sum(1 for n in template_names if n in existing_lower_names)

            items.append(
                {
                    "key": key,
                    "label": tpl["label"],
                    "description": tpl["description"],
                    "root_count": root_count,
                    "subcategory_count": subcategory_count,
                    "total_categories": tpl_total,
                    "seeded_count": seeded_count,
                    "already_seeded": tpl_total > 0 and seeded_count == tpl_total,
                    "categories": roots,
                }
            )

        return {
            "total_templates": len(items),
            "total_categories": total_categories,
            "data": items,
        }

    def seed_default_categories(
        self,
        tenant_id: int,
        templates: list[CategoryTemplateType],
        include_subcategories: bool = True,
        is_active: bool = True,
        commit: bool = True,
    ) -> dict:
        if any(tpl == CategoryTemplateType.ALL for tpl in templates):
            requested_keys = list(DEFAULT_CATEGORY_TEMPLATE_ORDER)
        else:
            requested_keys = list(dict.fromkeys(tpl.value for tpl in templates))

        specs: list[dict] = []
        for key in requested_keys:
            tpl = DEFAULT_CATEGORY_TEMPLATES[key]
            for root in tpl["categories"]:
                specs.append(
                    {
                        "name": root["name"],
                        "description": root.get("description"),
                        "is_active": is_active,
                        "parent_id": None,
                        "parent_name": None,
                        "update_description": False,
                        "update_parent": False,
                        "update_is_active": False,
                    }
                )
                if include_subcategories:
                    for sub in root.get("subcategories", []):
                        specs.append(
                            {
                                "name": sub["name"],
                                "description": sub.get("description"),
                                "is_active": is_active,
                                "parent_id": None,
                                "parent_name": root["name"],
                                "update_description": False,
                                "update_parent": False,
                                "update_is_active": False,
                            }
                        )

        result = self._upsert_category_batch(
            tenant_id=tenant_id,
            specs=specs,
            skip_existing=True,
            update_existing=False,
            commit=commit,
        )
        return {
            "templates_applied": requested_keys,
            "seeded_count": result["created_count"],
            "skipped_count": result["skipped_count"],
            "total_categories": result["total_categories"],
            "categories": result["categories"],
        }

    def bulk_import_categories(
        self,
        tenant_id: int,
        data: CategoryBulkImportRequest,
    ) -> dict:
        specs: list[dict] = []
        self._flatten_bulk_items(data.categories, inherited_parent_name=None, specs=specs)
        result = self._upsert_category_batch(
            tenant_id=tenant_id,
            specs=specs,
            skip_existing=data.skip_existing,
            update_existing=data.update_existing,
        )
        return {
            "created_count": result["created_count"],
            "updated_count": result["updated_count"],
            "skipped_count": result["skipped_count"],
            "total_processed": len(specs),
            "categories": result["categories"],
        }

    @classmethod
    def _flatten_bulk_items(
        cls,
        items: list[CategoryBulkImportItem],
        inherited_parent_name: Optional[str],
        specs: list[dict],
    ) -> None:
        for item in items:
            if inherited_parent_name is not None:
                parent_id = None
                parent_name = inherited_parent_name
                update_parent = True
            else:
                parent_id = item.parent_id
                parent_name = item.parent_name
                update_parent = (
                    item.parent_id is not None
                    or item.parent_name is not None
                    or "parent_id" in item.model_fields_set
                )

            specs.append(
                {
                    "name": item.name.strip(),
                    "description": item.description,
                    "slug": getattr(item, "slug", None),
                    "display_order": getattr(item, "display_order", 0) or 0,
                    "image_url": getattr(item, "image_url", None),
                    "is_active": item.is_active,
                    "parent_id": parent_id,
                    "parent_name": parent_name,
                    "update_description": (
                        item.description is not None or "description" in item.model_fields_set
                    ),
                    "update_slug": "slug" in item.model_fields_set,
                    "update_display_order": "display_order" in item.model_fields_set,
                    "update_image_url": "image_url" in item.model_fields_set,
                    "update_parent": update_parent,
                    "update_is_active": "is_active" in item.model_fields_set,
                }
            )
            if item.subcategories:
                cls._flatten_bulk_items(
                    item.subcategories,
                    inherited_parent_name=item.name.strip(),
                    specs=specs,
                )

    def _upsert_category_batch(
        self,
        tenant_id: int,
        specs: list[dict],
        skip_existing: bool,
        update_existing: bool,
        commit: bool = True,
    ) -> dict:
        existing_rows = (
            self.db.query(Category)
            .filter(Category.tenant_id == tenant_id)
            .all()
        )
        by_lower_name: dict[str, Category] = {
            c.name.strip().lower(): c for c in existing_rows
        }

        created_count = 0
        updated_count = 0
        skipped_count = 0
        staged: list[tuple[Category, dict, bool]] = []

        try:
            for spec in specs:
                lower_name = spec["name"].strip().lower()
                existing = by_lower_name.get(lower_name)
                if existing is not None:
                    if update_existing:
                        if spec["update_description"]:
                            existing.description = spec["description"]
                        if spec.get("update_slug"):
                            existing.slug = spec["slug"]
                        if spec.get("update_display_order"):
                            existing.display_order = spec["display_order"]
                        if spec.get("update_image_url"):
                            existing.image_url = spec["image_url"]
                        if spec["update_is_active"]:
                            existing.is_active = spec["is_active"]
                        staged.append((existing, spec, False))
                        updated_count += 1
                    elif skip_existing:
                        skipped_count += 1
                    else:
                        raise ConflictException(
                            f"Category '{spec['name']}' already exists"
                        )
                else:
                    cat = Category(
                        tenant_id=tenant_id,
                        name=spec["name"].strip(),
                        slug=self._resolve_unique_slug(
                            tenant_id=tenant_id,
                            name=spec["name"],
                            explicit_slug=spec.get("slug"),
                            store_id=None,
                        ),
                        description=spec["description"],
                        display_order=spec.get("display_order", 0) or 0,
                        image_url=spec.get("image_url"),
                        is_active=spec["is_active"],
                        parent_id=None,
                    )
                    self.db.add(cat)
                    by_lower_name[lower_name] = cat
                    staged.append((cat, spec, True))
                    created_count += 1

            if staged:
                self.db.flush()
                by_id: dict[int, Category] = {c.id: c for c in by_lower_name.values()}

                for cat, spec, is_new in staged:
                    if not is_new and not spec["update_parent"]:
                        continue

                    if spec["parent_id"] is not None:
                        parent = by_id.get(spec["parent_id"])
                        if parent is None:
                            raise NotFoundException(
                                f"Parent category {spec['parent_id']} not found"
                            )
                        cat.parent_id = parent.id
                    elif spec["parent_name"] is not None:
                        parent = by_lower_name.get(spec["parent_name"].strip().lower())
                        if parent is None:
                            raise NotFoundException(
                                f"Parent category '{spec['parent_name']}' not found"
                            )
                        cat.parent_id = parent.id
                    else:
                        cat.parent_id = None

                # Detect cycles (self-parent or multi-hop loops) in final hierarchy
                for cat, _spec, _is_new in staged:
                    visited = {cat.id}
                    curr_parent_id = cat.parent_id
                    while curr_parent_id is not None:
                        if curr_parent_id in visited:
                            raise AppException(
                                detail=(
                                    f"Circular parent reference detected for category '{cat.name}'"
                                ),
                                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            )
                        visited.add(curr_parent_id)
                        parent_obj = by_id.get(curr_parent_id)
                        curr_parent_id = (
                            parent_obj.parent_id if parent_obj is not None else None
                        )

                if commit:
                    self.db.commit()
        except IntegrityError:
            if commit:
                self.db.rollback()
            raise ConflictException("Category import conflict")
        except Exception:
            if commit:
                self.db.rollback()
            raise

        return {
            "created_count": created_count,
            "updated_count": updated_count,
            "skipped_count": skipped_count,
            "total_categories": len(by_lower_name),
            "categories": self.get_category_tree(tenant_id=tenant_id),
        }

    def export_categories(
        self,
        tenant_id: int,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        root_only: bool = False,
        subcategories_only: bool = False,
        parent_id: Optional[int] = None,
        sort_by: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        format: str = "excel",
    ) -> tuple[BytesIO, str, str]:
        self._validate_hierarchy_filters(root_only, subcategories_only, parent_id)

        f_clean = format.value if hasattr(format, "value") else str(format).strip().lower()
        if f_clean not in ["excel", "csv"]:
            raise AppException(f"Unsupported export format '{format}'. Choose from: excel, csv")

        categories = self.repository.get_all(
            tenant_id=tenant_id,
            search=search,
            is_active=is_active,
            root_only=root_only,
            subcategories_only=subcategories_only,
            parent_id=parent_id,
            sort_by=sort_by,
            store_id=store_id,
        )

        all_tenant_cats = self.db.query(Category.id, Category.name).filter(Category.tenant_id == tenant_id).all()
        parent_map = {cid: cname for cid, cname in all_tenant_cats}
        product_counts = self.repository.get_product_counts_by_category(
            tenant_id=tenant_id,
            store_id=store_id,
            in_store_only=in_store_only,
        )

        headers = [
            "Category ID",
            "Category Name",
            "Parent Category",
            "Status",
            "Total Products",
            "Description",
            "Created Date",
        ]

        rows = []
        for c in categories:
            parent_name = parent_map.get(c.parent_id, "Root") if c.parent_id else "Root"
            status_str = "Active" if c.is_active else "Inactive"
            prod_count = product_counts.get(c.id, 0)
            created_str = c.created_at.strftime("%Y-%m-%d %H:%M:%S") if c.created_at else ""
            rows.append([
                c.id,
                c.name,
                parent_name,
                status_str,
                prod_count,
                c.description or "",
                created_str,
            ])

        timestamp_str = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        from app.core.export_utils import build_csv_bytes
        from app.services.document_settings_service import DocumentSettingsService

        branding = DocumentSettingsService(self.db).resolve_branding(
            tenant_id=tenant_id,
            store_id=store_id,
        )
        from app.models.store import Store
        store_label = "All Stores"
        if store_id:
            store_obj = self.db.query(Store).filter(Store.id == store_id, Store.tenant_id == tenant_id).first()
            store_label = store_obj.name if store_obj else f"Store #{store_id}"
        export_meta = {
            "Store": store_label,
            "Store ID": str(store_id) if store_id else "All Stores",
            "Status": "Active" if is_active is True else ("Inactive" if is_active is False else "All"),
            "Total Categories": len(rows),
        }

        if f_clean == "excel":
            output = ExcelExportService().export_to_stream(
                sheet_title="Categories",
                headers=headers,
                rows=rows,
                branding=branding,
                metadata=export_meta,
            )
            return (
                output,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                f"categories_export_{timestamp_str}.xlsx",
            )
        else:
            csv_bytes = build_csv_bytes(
                headers=headers,
                rows=rows,
                branding=branding,
                title="Categories Export",
                metadata=export_meta,
            )
            bytes_output = BytesIO(csv_bytes)
            bytes_output.seek(0)
            return (
                bytes_output,
                "text/csv; charset=utf-8",
                f"categories_export_{timestamp_str}.csv",
            )