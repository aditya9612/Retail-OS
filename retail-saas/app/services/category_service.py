import csv
from datetime import datetime
from decimal import Decimal
from io import BytesIO, StringIO
import re
from typing import Optional
from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.constants.default_categories import (
    DEFAULT_CATEGORY_TEMPLATES,
    DEFAULT_CATEGORY_TEMPLATE_ORDER,
)
from app.core.exceptions import AppException, ConflictException, NotFoundException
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

    def create_category(
        self,
        tenant_id: int,
        data: CategoryCreate,
    ) -> Category:
        if data.parent_id is not None:
            parent = self.repository.get_by_id(
                tenant_id=tenant_id,
                category_id=data.parent_id,
            )
            if not parent:
                raise NotFoundException("Parent category not found")

        # Check duplicate category name within the same tenant
        if self.repository.get_by_name(tenant_id=tenant_id, name=data.name):
            raise ConflictException(f"Category with name '{data.name.strip()}' already exists")

        try:
            return self.repository.create(
                tenant_id=tenant_id,
                name=data.name,
                description=data.description,
                parent_id=data.parent_id,
                is_active=getattr(data, "is_active", True),
            )
        except IntegrityError:
            self.db.rollback()
            raise ConflictException("Category could not be created due to database conflict")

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
        sub_counts = self.repository.get_subcategory_counts_by_parent(tenant_id=tenant_id)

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
        )
        counts = self.repository.get_counts(tenant_id=tenant_id)
        return items, total, counts

    def _get_subcategory_or_404(self, tenant_id: int, subcategory_id: int) -> Category:
        category = self.repository.get_by_id(tenant_id=tenant_id, category_id=subcategory_id)
        if not category or category.parent_id is None:
            raise NotFoundException("Subcategory not found")
        return category

    def create_subcategory(
        self,
        tenant_id: int,
        data: SubcategoryCreate,
    ) -> Category:
        subcategory = self.create_category(tenant_id=tenant_id, data=data)
        return self._enrich_category_items(tenant_id=tenant_id, items=[subcategory])[0]

    def list_subcategories(
        self,
        tenant_id: int,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        parent_id: Optional[int] = None,
        sort_by: Optional[str] = None,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> tuple[list[Category], int, dict[str, int]]:
        items, total, _ = self.list_categories(
            tenant_id=tenant_id,
            search=search,
            is_active=is_active,
            root_only=False,
            subcategories_only=True,
            parent_id=parent_id,
            sort_by=sort_by,
            store_id=store_id,
            in_store_only=in_store_only,
            page=page,
            page_size=page_size,
        )
        counts = self.repository.get_counts(tenant_id=tenant_id, subcategories_only=True)
        return items, total, counts

    def get_subcategory(
        self,
        tenant_id: int,
        subcategory_id: int,
        *,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> Category:
        subcategory = self._get_subcategory_or_404(tenant_id, subcategory_id)
        return self._enrich_category_items(
            tenant_id=tenant_id,
            items=[subcategory],
            store_id=store_id,
            in_store_only=in_store_only,
        )[0]

    def update_subcategory(
        self,
        tenant_id: int,
        subcategory_id: int,
        data: SubcategoryUpdate,
    ) -> Category:
        self._get_subcategory_or_404(tenant_id, subcategory_id)
        updated = self.update_category(tenant_id=tenant_id, category_id=subcategory_id, data=data)
        return self._enrich_category_items(tenant_id=tenant_id, items=[updated])[0]

    def set_subcategory_active(
        self,
        tenant_id: int,
        subcategory_id: int,
        is_active: bool,
        *,
        cascade: bool = False,
    ) -> Category:
        self._get_subcategory_or_404(tenant_id, subcategory_id)
        updated = self.set_category_active(
            tenant_id=tenant_id,
            category_id=subcategory_id,
            is_active=is_active,
            cascade=cascade,
        )
        return self._enrich_category_items(tenant_id=tenant_id, items=[updated])[0]

    def delete_subcategory(
        self,
        tenant_id: int,
        subcategory_id: int,
        reassign_to_category_id: Optional[int] = None,
    ) -> dict:
        self._get_subcategory_or_404(tenant_id, subcategory_id)
        return self.delete_category(
            tenant_id=tenant_id,
            category_id=subcategory_id,
            reassign_to_category_id=reassign_to_category_id,
        )

    def get_category(
        self,
        tenant_id: int,
        category_id: int,
        *,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> Category:
        category = self.repository.get_by_id(
            tenant_id=tenant_id,
            category_id=category_id,
        )
        if not category:
            raise NotFoundException("Category not found")

        return self._enrich_category_items(
            tenant_id=tenant_id,
            items=[category],
            store_id=store_id,
            in_store_only=in_store_only,
        )[0]

    def get_category_details(
        self,
        tenant_id: int,
        category_id: int,
        *,
        store_id: Optional[int] = None,
        in_store_only: bool = False,
    ) -> Category:
        return self.get_category(
            tenant_id,
            category_id,
            store_id=store_id,
            in_store_only=in_store_only,
        )

    def update_category(
        self,
        tenant_id: int,
        category_id: int,
        data: CategoryUpdate,
    ) -> Category:
        category = self.repository.get_by_id(
            tenant_id=tenant_id,
            category_id=category_id,
        )
        if not category:
            raise NotFoundException("Category not found")

        update_parent_id = "parent_id" in data.model_fields_set
        update_description = "description" in data.model_fields_set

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

        if data.name is not None:
            existing = self.repository.get_by_name(tenant_id=tenant_id, name=data.name)
            if existing and existing.id != category_id:
                raise ConflictException(f"Category with name '{data.name.strip()}' already exists")

        try:
            return self.repository.update(
                category=category,
                name=data.name,
                description=data.description,
                parent_id=data.parent_id,
                is_active=getattr(data, "is_active", None),
                update_parent_id=update_parent_id,
                update_description=update_description,
            )
        except IntegrityError:
            self.db.rollback()
            raise ConflictException("Category update conflict")

    def delete_category(
        self,
        tenant_id: int,
        category_id: int,
        reassign_to_category_id: Optional[int] = None,
    ) -> dict:
        category = self.repository.get_by_id(
            tenant_id=tenant_id,
            category_id=category_id,
        )
        if not category:
            raise NotFoundException("Category not found")

        if reassign_to_category_id is not None:
            if reassign_to_category_id == category_id:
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
            raise ConflictException(
                f"Cannot delete category: {child_count} subcategory(ies) are associated with it"
            )

        # Check or reassign associated products cleanly
        product_count = (
            self.db.query(Product)
            .filter(
                Product.tenant_id == tenant_id,
                Product.category_id == category_id,
            )
            .count()
        )
        if product_count > 0:
            if reassign_to_category_id is not None:
                (
                    self.db.query(Product)
                    .filter(
                        Product.tenant_id == tenant_id,
                        Product.category_id == category_id,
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

        try:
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
        categories = self.repository.get_all(tenant_id=tenant_id, sort_by=sort_by)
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
                "parent_id": cat.parent_id,
                "name": cat.name,
                "is_active": cat.is_active,
                "description": cat.description,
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
    ) -> tuple[list[Category], int]:
        parent = self.repository.get_by_id(tenant_id=tenant_id, category_id=category_id)
        if not parent:
            raise NotFoundException("Category not found")

        cleaned_search = self._clean_search(search)
        subcats, total = self.repository.get_subcategories(
            tenant_id=tenant_id,
            category_id=category_id,
            search=cleaned_search,
            is_active=is_active,
            sort_by=sort_by,
            page=page,
            page_size=page_size,
        )
        self._enrich_category_items(
            tenant_id=tenant_id,
            items=subcats,
            store_id=store_id,
            in_store_only=in_store_only,
            fixed_parent_name=parent.name,
        )
        return subcats, total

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
    ) -> dict:
        if min_price is not None and max_price is not None and min_price > max_price:
            raise AppException(
                detail="min_price cannot be greater than max_price",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        category = self.repository.get_by_id(tenant_id=tenant_id, category_id=category_id)
        if not category:
            raise NotFoundException("Category not found")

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
    ) -> Category:
        category = self.repository.get_by_id(tenant_id=tenant_id, category_id=category_id)
        if not category:
            raise NotFoundException("Category not found")

        if cascade:
            ids = self.repository.get_descendant_category_ids(tenant_id, category_id)
            self.repository.set_active_status_bulk(tenant_id, ids, is_active)
            self.db.refresh(category)
            return category

        return self.repository.set_active_status(category, is_active)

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
                    "is_active": item.is_active,
                    "parent_id": parent_id,
                    "parent_name": parent_name,
                    "update_description": (
                        item.description is not None or "description" in item.model_fields_set
                    ),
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
                        description=spec["description"],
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

        if f_clean == "excel":
            output = ExcelExportService().export_to_stream(
                sheet_title="Categories",
                headers=headers,
                rows=rows,
            )
            return (
                output,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                f"categories_export_{timestamp_str}.xlsx",
            )
        else:
            str_output = StringIO()
            writer = csv.writer(str_output)
            writer.writerow(headers)
            for r in rows:
                writer.writerow(r)
            bytes_output = BytesIO(str_output.getvalue().encode("utf-8"))
            bytes_output.seek(0)
            return (
                bytes_output,
                "text/csv",
                f"categories_export_{timestamp_str}.csv",
            )