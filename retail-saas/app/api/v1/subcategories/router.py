from typing import Optional
from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import require_permission, resolve_effective_store_id
from app.models.user import User
from app.schemas.category import (
    CategoryDeleteResponse,
    CategoryDetailResponse,
    CategorySortBy,
    SubcategoryCreate,
    SubcategoryListResponse,
    SubcategoryUpdate,
)
from app.services.category_service import CategoryService
from app.utils.pagination import resolve_optional_pagination


router = APIRouter(prefix="/subcategories", tags=["subcategories"])


@router.post(
    "",
    response_model=CategoryDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Subcategory",
    description="Creates a new subcategory linked to an existing parent category.",
)
def create_subcategory(
    data: SubcategoryCreate,
    user: User = Depends(require_permission("categories:create")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).create_subcategory(
        tenant_id=user.tenant_id,
        data=data,
    )


@router.get(
    "",
    response_model=SubcategoryListResponse,
    summary="List Subcategories",
    description="Lists subcategories separately with parent category details, filters, store-scoped product counts, and pagination.",
)
def list_subcategories(
    search: Optional[str] = Query(None, description="Search subcategory name or description"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    parent_id: Optional[int] = Query(None, gt=0, description="Filter by parent category ID"),
    sort_by: Optional[CategorySortBy] = Query(
        None,
        description="Sort subcategories: newest, oldest, name_asc, name_desc",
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
        cross_store_msg="Access denied: cannot view subcategories for another store",
    )
    subcategories, total, counts = CategoryService(db).list_subcategories(
        tenant_id=user.tenant_id,
        search=search,
        is_active=is_active,
        parent_id=parent_id,
        sort_by=sort_by.value if sort_by else None,
        store_id=effective_store_id,
        in_store_only=in_store_only,
        page=page,
        page_size=page_size,
    )
    eff_page, eff_size, total_pages = resolve_optional_pagination(total, page, page_size)

    return {
        "success": True,
        "message": (
            "Subcategories retrieved successfully"
            if subcategories
            else "No subcategories found"
        ),
        "total": total,
        "page": eff_page,
        "page_size": eff_size,
        "total_pages": total_pages,
        "counts": counts,
        "data": subcategories,
    }


@router.get(
    "/{subcategory_id}",
    response_model=CategoryDetailResponse,
    summary="Get Subcategory Details",
    description="Retrieves a single subcategory with parent category name and store-scoped product count.",
)
def get_subcategory(
    subcategory_id: int = Path(..., gt=0, description="Subcategory ID must be greater than 0"),
    store_id: Optional[int] = Query(None, gt=0, description="Scope product_count to a store ID"),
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
        cross_store_msg="Access denied: cannot view subcategory details for another store",
    )
    return CategoryService(db).get_subcategory(
        tenant_id=user.tenant_id,
        subcategory_id=subcategory_id,
        store_id=effective_store_id,
        in_store_only=in_store_only,
    )


@router.put(
    "/{subcategory_id}",
    response_model=CategoryDetailResponse,
    summary="Update Subcategory",
    description="Updates a subcategory's name, description, parent category, or active status.",
)
def update_subcategory(
    data: SubcategoryUpdate,
    subcategory_id: int = Path(..., gt=0, description="Subcategory ID must be greater than 0"),
    user: User = Depends(require_permission("categories:update")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).update_subcategory(
        tenant_id=user.tenant_id,
        subcategory_id=subcategory_id,
        data=data,
    )


@router.patch(
    "/{subcategory_id}/activate",
    response_model=CategoryDetailResponse,
    summary="Activate Subcategory",
    description="Marks a subcategory active (optionally cascading to nested child subcategories when cascade=true).",
)
def activate_subcategory(
    subcategory_id: int = Path(..., gt=0, description="Subcategory ID must be greater than 0"),
    cascade: bool = Query(
        False,
        description="When true, also activates nested descendant subcategories",
    ),
    user: User = Depends(require_permission("categories:update")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).set_subcategory_active(
        tenant_id=user.tenant_id,
        subcategory_id=subcategory_id,
        is_active=True,
        cascade=cascade,
    )


@router.patch(
    "/{subcategory_id}/deactivate",
    response_model=CategoryDetailResponse,
    summary="Deactivate Subcategory",
    description="Marks a subcategory inactive (optionally cascading to nested child subcategories when cascade=true).",
)
def deactivate_subcategory(
    subcategory_id: int = Path(..., gt=0, description="Subcategory ID must be greater than 0"),
    cascade: bool = Query(
        False,
        description="When true, also deactivates nested descendant subcategories",
    ),
    user: User = Depends(require_permission("categories:update")),
    db: Session = Depends(get_db),
):
    return CategoryService(db).set_subcategory_active(
        tenant_id=user.tenant_id,
        subcategory_id=subcategory_id,
        is_active=False,
        cascade=cascade,
    )


@router.delete(
    "/{subcategory_id}",
    response_model=CategoryDeleteResponse,
    summary="Delete Subcategory",
    description="Deletes a subcategory when unused, or moves its products to reassign_to_category_id before deleting.",
)
def delete_subcategory(
    subcategory_id: int = Path(..., gt=0, description="Subcategory ID must be greater than 0"),
    reassign_to_category_id: Optional[int] = Query(
        None,
        gt=0,
        description="Optional target category or subcategory ID to move existing products before deleting",
    ),
    user: User = Depends(require_permission("categories:delete")),
    db: Session = Depends(get_db),
):
    result = CategoryService(db).delete_subcategory(
        tenant_id=user.tenant_id,
        subcategory_id=subcategory_id,
        reassign_to_category_id=reassign_to_category_id,
    )
    return {
        "success": True,
        "message": "Subcategory deleted successfully",
        "data": result,
    }
