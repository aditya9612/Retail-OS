from decimal import Decimal
import re
from typing import Optional
from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import require_permission, resolve_effective_store_id
from app.models.user import User
from app.schemas.category import (
    PLACEHOLDER_VALUES,
    CategoryCreate,
    CategoryDeleteResponse,
    CategoryDetailResponse,
    CategoryExportFormat,
    CategoryExportIsActive,
    CategoryListResponse,
    CategoryProductSortBy,
    CategoryProductStockStatus,
    CategoryProductsResponse,
    CategoryResponse,
    CategorySeedRequest,
    CategorySeedResponse,
    CategorySortBy,
    CategorySubcategoryListResponse,
    CategorySummaryResponse,
    CategoryTemplateListResponse,
    CategoryTemplateType,
    CategoryTreeResponse,
    CategoryUpdate,
    SubcategoryCreate,
    SubcategoryUpdate,
)
from app.services.category_service import CategoryService
from app.utils.pagination import resolve_optional_pagination


router = APIRouter(prefix="/categories", tags=["categories"])


@router.post(
    "",
    response_model=CategoryResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Category",
    description="Creates a new product category or subcategory under an optional parent category.",
)
def create_category(
    data: CategoryCreate,
    store_id: Optional[int] = Query(None, gt=0, description="Optional store ID (defaults to X-Store-Id or tenant-wide when omitted)"),
    user: User = Depends(require_permission("categories:create")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).create_category(
        tenant_id=user.tenant_id,
        data=data,
        user=user,
        store_id=store_id,
    )


@router.get(
    "",
    response_model=CategoryListResponse,
    summary="List Categories",
    description="Lists categories with search, active status, hierarchy, sorting, store-scoped product counts, and pagination.",
)
def list_categories(
    search: Optional[str] = Query(None, description="Search category name or description"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    root_only: bool = Query(False, description="Filter root categories only"),
    subcategories_only: bool = Query(False, description="Filter subcategories only (categories with a parent)"),
    parent_id: Optional[int] = Query(None, gt=0, description="Filter by parent category ID"),
    sort_by: Optional[CategorySortBy] = Query(
        None,
        description="Sort categories: newest, oldest, name_asc, name_desc",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Filter product_count by store ID"),
    in_store_only: bool = Query(
        False,
        description="When true with a selected store, count only products stocked in that store",
    ),
    page: Optional[int] = Query(None, ge=1, description="Page number"),
    page_size: Optional[int] = Query(None, ge=1, le=100, description="Items per page"),
    user: User = Depends(require_permission("categories:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view category catalog for another store",
    )
    categories, total, counts = CategoryService(db).list_categories(
        tenant_id=user.tenant_id,
        search=search,
        is_active=is_active,
        root_only=root_only,
        subcategories_only=subcategories_only,
        parent_id=parent_id,
        sort_by=sort_by.value if sort_by else None,
        store_id=effective_store_id,
        in_store_only=in_store_only,
        page=page,
        page_size=page_size,
    )
    eff_page, eff_size, total_pages = resolve_optional_pagination(total, page, page_size)
    root_categories = [c for c in categories if c.parent_id is None]
    subcategories = [c for c in categories if c.parent_id is not None]

    return {
        "success": True,
        "message": (
            "Categories retrieved successfully"
            if categories
            else "No categories found"
        ),
        "total": total,
        "page": eff_page,
        "page_size": eff_size,
        "total_pages": total_pages,
        "counts": counts,
        "categories": root_categories,
        "subcategories": subcategories,
        "data": categories,
    }


@router.get(
    "/summary",
    response_model=CategorySummaryResponse,
    summary="Get Category Summary",
    description="Returns catalog KPIs including category/subcategory breakdown, active/inactive counts, empty categories, and top categories by product count.",
)
def get_category_summary(
    store_id: Optional[int] = Query(None, gt=0, description="Scope product counts to a store ID"),
    in_store_only: bool = Query(
        False,
        description="When true with a selected store, count only products stocked in that store",
    ),
    user: User = Depends(require_permission("categories:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view category summary for another store",
    )
    data = CategoryService(db).get_category_summary(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        in_store_only=in_store_only,
    )
    return {
        "success": True,
        "message": "Category summary retrieved successfully",
        "data": data,
    }


@router.get(
    "/tree",
    response_model=CategoryTreeResponse,
    summary="Get Category Tree",
    description="Returns hierarchical category tree with active, search, sort filters and store-scoped product counts.",
)
def get_category_tree(
    is_active: Optional[bool] = Query(None, description="Filter tree nodes by active status"),
    search: Optional[str] = Query(None, description="Filter matching categories while preserving ancestor paths"),
    sort_by: Optional[CategorySortBy] = Query(
        None,
        description="Sort sibling nodes: newest, oldest, name_asc, name_desc",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Scope product counts to a store ID"),
    in_store_only: bool = Query(
        False,
        description="When true with a selected store, count only products stocked in that store",
    ),
    user: User = Depends(require_permission("categories:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view category tree for another store",
    )
    tree = CategoryService(db).get_category_tree(
        user.tenant_id,
        is_active=is_active,
        search=search,
        sort_by=sort_by.value if sort_by else None,
        store_id=effective_store_id,
        in_store_only=in_store_only,
    )
    categories_count, subcategories_count = CategoryService.count_tree_breakdown(tree)
    return {
        "success": True,
        "message": (
            "Category tree retrieved successfully"
            if tree
            else "No categories found"
        ),
        "categories_count": categories_count,
        "subcategories_count": subcategories_count,
        "data": tree,
    }


@router.get(
    "/export",
    summary="Export Categories Report",
    description="Exports tenant categories report to Excel or CSV with hierarchy, status, store-scoped product counts, and timestamps.",
    responses={
        200: {
            "description": "Categories export file (Excel .xlsx or CSV)",
            "content": {
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {
                    "schema": {"type": "string", "format": "binary"}
                },
                "text/csv": {
                    "schema": {"type": "string", "format": "binary"}
                },
            },
        }
    },
)
def export_categories(
    format: CategoryExportFormat = Query(..., description="Export format (required: 'excel', 'csv')"),
    is_active: CategoryExportIsActive = Query(..., description="Filter by active status: 'all', 'true', 'false'"),
    search: Optional[str] = Query(None, description="Optional search keyword in category name or description"),
    root_only: bool = Query(False, description="Export root categories only"),
    subcategories_only: bool = Query(False, description="Export subcategories only (categories with a parent)"),
    parent_id: Optional[int] = Query(None, gt=0, description="Filter export by parent category ID"),
    sort_by: Optional[CategorySortBy] = Query(
        None,
        description="Sort exported categories: newest, oldest, name_asc, name_desc",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Scope product counts to a store ID"),
    in_store_only: bool = Query(
        False,
        description="When true with a selected store, count only products stocked in that store",
    ),
    user: User = Depends(require_permission("categories:read")),
    db: Session = Depends(get_db),
):
    cleaned_search = None
    if search is not None:
        s = search.strip()
        if not s or s.lower() in PLACEHOLDER_VALUES or (len(s) > 1 and len(set(s)) == 1 and s[0] in "-_.*!@#$%^&"):
            raise HTTPException(status_code=422, detail="Invalid search query parameter")
        if len(s) > 100:
            raise HTTPException(status_code=422, detail="Search query cannot exceed 100 characters")
        if not re.search(r"[a-zA-Z0-9]", s):
            raise HTTPException(status_code=422, detail="Search query must contain alphanumeric characters")
        cleaned_search = s

    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot export categories for another store",
    )

    is_active_val: Optional[bool] = None
    if is_active == CategoryExportIsActive.true or str(is_active).lower() == "true":
        is_active_val = True
    elif is_active == CategoryExportIsActive.false or str(is_active).lower() == "false":
        is_active_val = False

    buffer, media_type, filename = CategoryService(db).export_categories(
        tenant_id=user.tenant_id,
        is_active=is_active_val,
        search=cleaned_search,
        root_only=root_only,
        subcategories_only=subcategories_only,
        parent_id=parent_id,
        sort_by=sort_by.value if sort_by else None,
        store_id=effective_store_id,
        in_store_only=in_store_only,
        format=format.value,
    )
    return StreamingResponse(
        buffer,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/templates",
    response_model=CategoryTemplateListResponse,
    summary="List Default Retail Category Templates",
    description=(
        "Preview built-in multi-industry retail category hierarchies "
        "(Grocery, Fashion, Electronics, Home & Kitchen, Beauty & Personal Care, "
        "Pharmacy, Books & Stationery, Sports & Toys, Automotive) along with current tenant seeding status."
    ),
)
def get_category_templates(
    template: Optional[CategoryTemplateType] = Query(
        default=None,
        description="Optional template key filter (e.g. 'grocery', 'fashion')",
    ),
    search: Optional[str] = Query(
        default=None,
        description="Search templates or category names within templates",
    ),
    user: User = Depends(require_permission("categories:read")),
    db: Session = Depends(get_db),
):
    result = CategoryService(db).get_default_templates(
        tenant_id=user.tenant_id,
        template=template,
        search=search,
    )
    return {
        "success": True,
        "message": "Default category templates fetched successfully",
        **result,
    }


@router.post(
    "/seed-defaults",
    response_model=CategorySeedResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Seed Default Retail Categories",
    description=(
        "Seed ready-made multi-industry retail category hierarchies for the current tenant. "
        "Call without a body (or template='all') to add all retail verticals, or pass specific "
        "templates such as ['grocery', 'fashion']. Existing categories are skipped safely."
    ),
)
def seed_default_categories(
    template: Optional[CategoryTemplateType] = Query(
        default=None,
        description="Optional single template shortcut when no specific JSON body templates list is supplied",
    ),
    payload: Optional[CategorySeedRequest] = Body(default=None),
    user: User = Depends(require_permission("categories:create")),
    db: Session = Depends(get_db),
):
    if payload is not None:
        if (
            template is not None
            and template != CategoryTemplateType.ALL
            and payload.templates == [CategoryTemplateType.ALL]
        ):
            templates = [template]
        elif template is not None and "templates" not in payload.model_fields_set:
            templates = [template]
        else:
            templates = payload.templates
        include_subcategories = payload.include_subcategories
        is_active = payload.is_active
    else:
        templates = [template] if template is not None else [CategoryTemplateType.ALL]
        include_subcategories = True
        is_active = True

    data = CategoryService(db).seed_default_categories(
        tenant_id=user.tenant_id,
        templates=templates,
        include_subcategories=include_subcategories,
        is_active=is_active,
    )
    return {
        "success": True,
        "message": (
            f"Seeded {data['seeded_count']} categories "
            f"({data['skipped_count']} skipped)"
        ),
        "data": data,
    }


@router.get(
    "/{category_id}/subcategories",
    response_model=CategorySubcategoryListResponse,
    summary="Get Category Subcategories",
    description="Lists direct child subcategories with search, active status, sorting, store-scoped product counts, and optional pagination.",
)
def get_subcategories(
    category_id: int = Path(
        ...,
        gt=0,
        description="Category ID must be greater than 0",
    ),
    search: Optional[str] = Query(None, description="Search subcategory name or description"),
    is_active: Optional[bool] = Query(None, description="Filter subcategories by active status"),
    sort_by: Optional[CategorySortBy] = Query(
        None,
        description="Sort subcategories: name_asc (default), name_desc, newest, oldest, display_order",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Scope product_count to a store ID"),
    in_store_only: bool = Query(
        False,
        description="When true with a selected store, count only products stocked in that store",
    ),
    page: Optional[int] = Query(None, ge=1, description="Optional page number"),
    page_size: Optional[int] = Query(None, ge=1, le=100, description="Optional items per page"),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("categories:read")),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view subcategories for another store",
    )
    subcats, total, counts = CategoryService(db).get_subcategories(
        tenant_id=user.tenant_id,
        category_id=category_id,
        search=search,
        is_active=is_active,
        sort_by=sort_by.value if sort_by else None,
        store_id=effective_store_id,
        in_store_only=in_store_only,
        page=page,
        page_size=page_size,
        user=user,
    )
    eff_page, eff_size, total_pages = resolve_optional_pagination(total, page, page_size)

    return {
        "success": True,
        "message": (
            "Subcategories retrieved successfully"
            if subcats
            else "No subcategories found"
        ),
        "total": total,
        "page": eff_page,
        "page_size": eff_size,
        "total_pages": total_pages,
        "counts": counts,
        "data": subcats,
    }


@router.post(
    "/{category_id}/subcategories",
    response_model=CategoryDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Subcategory",
    description="Creates a new subcategory directly under the specified parent category.",
)
def create_subcategory(
    data: SubcategoryCreate,
    category_id: int = Path(..., gt=0, description="Parent category ID must be greater than 0"),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store ID"),
    user: User = Depends(require_permission("categories:create")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).create_subcategory(
        tenant_id=user.tenant_id,
        parent_category_id=category_id,
        data=data,
        user=user,
        store_id=store_id,
    )


@router.patch(
    "/{category_id}/subcategories/{subcategory_id}",
    response_model=CategoryDetailResponse,
    summary="Partially Update Subcategory",
    description="Partially updates a subcategory belonging to the specified parent category.",
)
def patch_subcategory(
    data: SubcategoryUpdate,
    category_id: int = Path(..., gt=0, description="Parent category ID must be greater than 0"),
    subcategory_id: int = Path(..., gt=0, description="Subcategory ID must be greater than 0"),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    cascade: bool = Query(False, description="When true with is_active, also updates nested descendants"),
    user: User = Depends(require_permission("categories:update")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).update_subcategory(
        tenant_id=user.tenant_id,
        parent_category_id=category_id,
        subcategory_id=subcategory_id,
        data=data,
        user=user,
        store_id=store_id,
        cascade=cascade,
    )


@router.delete(
    "/{category_id}/subcategories/{subcategory_id}",
    response_model=CategoryDeleteResponse,
    summary="Delete Subcategory",
    description="Deletes a subcategory under the specified parent category, optionally reassigning products or child subcategories.",
)
def delete_subcategory(
    category_id: int = Path(..., gt=0, description="Parent category ID must be greater than 0"),
    subcategory_id: int = Path(..., gt=0, description="Subcategory ID must be greater than 0"),
    reassign_to_category_id: Optional[int] = Query(
        None,
        gt=0,
        description="Optional target category ID to move existing products before deleting",
    ),
    reassign_subcategories_to_id: Optional[int] = Query(
        None,
        gt=0,
        description="Optional target category ID to move nested subcategories before deleting",
    ),
    cascade_subcategories: bool = Query(
        False,
        description="When true, deletes nested child subcategories along with this subcategory",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("categories:delete")),
    db: Session = Depends(get_db),
):
    result = CategoryService(db).delete_subcategory(
        tenant_id=user.tenant_id,
        parent_category_id=category_id,
        subcategory_id=subcategory_id,
        reassign_to_category_id=reassign_to_category_id,
        reassign_subcategories_to_id=reassign_subcategories_to_id,
        cascade_subcategories=cascade_subcategories,
        user=user,
        store_id=store_id,
    )
    return {
        "success": True,
        "message": "Subcategory deleted successfully",
        "data": result,
    }


@router.get(
    "/{category_id}/products",
    response_model=CategoryProductsResponse,
    summary="Get Category Products",
    description="Lists products under a category (optionally including child subcategories) with search, brand, price, stock status, sorting, and store-scoped stock.",
)
def get_category_products(
    category_id: int = Path(
        ...,
        gt=0,
        description="Category ID must be greater than 0",
    ),
    search: Optional[str] = Query(None, description="Search product name, SKU, barcode, or brand"),
    is_active: Optional[bool] = Query(None, description="Filter product by active status"),
    brand: Optional[str] = Query(None, description="Filter products by brand name"),
    stock_status: Optional[CategoryProductStockStatus] = Query(
        None,
        description="Filter by stock status: in_stock, low_stock, out_of_stock",
    ),
    min_price: Optional[Decimal] = Query(None, ge=0, description="Minimum selling price"),
    max_price: Optional[Decimal] = Query(None, ge=0, description="Maximum selling price"),
    sort_by: Optional[CategoryProductSortBy] = Query(
        None,
        description="Sort products: name_asc (default), name_desc, price_asc, price_desc, created_asc, created_desc",
    ),
    include_subcategories: bool = Query(
        True,
        description="Include products from all nested child subcategories (defaults to true)",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Filter products and live stock by store ID"),
    in_store_only: bool = Query(False, description="When true with a selected store, return only products stocked in that store"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("categories:read")),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view category products for another store",
    )
    return CategoryService(db).get_category_products(
        tenant_id=user.tenant_id,
        category_id=category_id,
        search=search,
        is_active=is_active,
        brand=brand,
        stock_status=stock_status.value if stock_status else None,
        min_price=min_price,
        max_price=max_price,
        sort_by=sort_by.value if sort_by else None,
        include_subcategories=include_subcategories,
        page=page,
        page_size=page_size,
        store_id=effective_store_id,
        in_store_only=in_store_only,
        user=user,
    )


@router.put(
    "/{category_id}",
    response_model=CategoryDetailResponse,
    summary="Update Category",
    description="Updates a category's name, description, slug, display_order, image_url, store_id, parent hierarchy, or active status.",
)
def update_category(
    data: CategoryUpdate,
    category_id: int = Path(
        ...,
        gt=0,
        description="Category ID must be greater than 0",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    cascade: bool = Query(
        False,
        description="When true with is_active, also updates all descendant subcategories",
    ),
    user: User = Depends(require_permission("categories:update")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).update_category(
        tenant_id=user.tenant_id,
        category_id=category_id,
        data=data,
        user=user,
        store_id=store_id,
        cascade=cascade,
    )


@router.patch(
    "/{category_id}/activate",
    response_model=CategoryDetailResponse,
    summary="Activate Category",
    description="Marks a category active (optionally cascading to all child subcategories when cascade=true).",
)
def activate_category(
    category_id: int = Path(
        ...,
        gt=0,
        description="Category ID must be greater than 0",
    ),
    cascade: bool = Query(
        False,
        description="When true, also activates all descendant subcategories",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("categories:update")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).set_category_active(
        tenant_id=user.tenant_id,
        category_id=category_id,
        is_active=True,
        cascade=cascade,
        user=user,
        store_id=store_id,
    )


@router.patch(
    "/{category_id}/deactivate",
    response_model=CategoryDetailResponse,
    summary="Deactivate Category",
    description="Marks a category inactive (optionally cascading to all child subcategories when cascade=true).",
)
def deactivate_category(
    category_id: int = Path(
        ...,
        gt=0,
        description="Category ID must be greater than 0",
    ),
    cascade: bool = Query(
        False,
        description="When true, also deactivates all descendant subcategories",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("categories:update")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).set_category_active(
        tenant_id=user.tenant_id,
        category_id=category_id,
        is_active=False,
        cascade=cascade,
        user=user,
        store_id=store_id,
    )


@router.delete(
    "/{category_id}",
    response_model=CategoryDeleteResponse,
    summary="Delete Category",
    description="Deletes a category when unused, or moves its products/subcategories or cascades deletion.",
)
def delete_category(
    category_id: int = Path(
        ...,
        gt=0,
        description="Category ID must be greater than 0",
    ),
    reassign_to_category_id: Optional[int] = Query(
        None,
        gt=0,
        description="Optional target category ID to move existing products before deleting",
    ),
    reassign_subcategories_to_id: Optional[int] = Query(
        None,
        gt=0,
        description="Optional target category ID to move direct child subcategories before deleting",
    ),
    cascade_subcategories: bool = Query(
        False,
        description="When true, deletes nested child subcategories along with this category",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("categories:delete")),
    db: Session = Depends(get_db),
):
    result = CategoryService(db).delete_category(
        tenant_id=user.tenant_id,
        category_id=category_id,
        reassign_to_category_id=reassign_to_category_id,
        reassign_subcategories_to_id=reassign_subcategories_to_id,
        cascade_subcategories=cascade_subcategories,
        user=user,
        store_id=store_id,
    )
    return {
        "success": True,
        "message": "Category deleted successfully",
        "data": result,
    }
