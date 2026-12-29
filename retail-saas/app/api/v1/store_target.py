
from typing import Optional

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import (
    enforce_single_store_access,
    get_user_assigned_store_ids,
    is_tenant_wide_authorized,
    require_permission,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.user import User
from app.schemas.store_target import (
    StoreTargetCreate,
    StoreTargetLeaderboardResponse,
    StoreTargetProgressResponse,
    StoreTargetResponse,
    StoreTargetSummaryResponse,
    StoreTargetUpdate,
)
from app.services.store_target_service import StoreTargetService


router = APIRouter(
    prefix="/store-targets",
    tags=["Store Targets"],
)


def _get_authorized_target(db: Session, current_user: User, target_id: int):
    assigned_ids = get_user_assigned_store_ids(current_user, db)
    if is_tenant_wide_authorized(current_user, db) or len(assigned_ids) > 1:
        staff_scope = None
    else:
        staff_scope = current_user.store_id

    target = StoreTargetService.get_target(
        db=db,
        tenant_id=current_user.tenant_id,
        target_id=target_id,
        current_user_store_id=staff_scope,
    )

    enforce_single_store_access(
        db,
        current_user,
        target.store_id,
        cross_store_msg="Access denied: cannot access target of another store",
        not_found_msg="Store target not found",
    )

    effective_scope = (
        None
        if is_tenant_wide_authorized(current_user, db)
        else target.store_id
    )
    return target, effective_scope


@router.post(
    "",
    response_model=StoreTargetResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Store Target",
    description="Creates a new business or sales target for a store within the organization.",
)
def create_target(
    data: StoreTargetCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("store_targets:create")),
):
    authorized_store_id = resolve_authorized_store_id(
        db,
        current_user,
        data.store_id,
        allow_tenant_default=False,
        allow_unscoped_if_tenant_wide=False,
        require_active=False,
        cross_store_msg="Access denied: managers can only create targets for their assigned store",
        not_found_msg="Store not found",
    )

    if authorized_store_id != data.store_id:
        data = data.model_copy(update={"store_id": authorized_store_id})

    staff_scope = (
        None
        if is_tenant_wide_authorized(current_user, db)
        else authorized_store_id
    )

    return StoreTargetService.create_target(
        db=db,
        tenant_id=current_user.tenant_id,
        data=data,
        current_user_store_id=staff_scope,
    )


@router.get(
    "",
    response_model=list[StoreTargetResponse],
    status_code=status.HTTP_200_OK,
    summary="List Store Targets",
    description="Retrieves a list of store targets for the organization with optional filtering.",
)
def get_targets(
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Filter targets by store ID",
    ),
    status: Optional[str] = Query(
        default=None,
        description="Filter targets by status (active, inactive, completed, cancelled)",
    ),
    period: Optional[str] = Query(
        default=None,
        description="Filter targets by period (all, daily, weekly, 15_days, monthly, quarterly, yearly)",
    ),
    target_type: Optional[str] = Query(
        default=None,
        description="Filter targets by target type (e.g. Sales, Orders)",
    ),
    skip: Optional[int] = Query(
        default=None,
        ge=0,
        description="Number of records to skip for pagination",
    ),
    limit: Optional[int] = Query(
        default=None,
        gt=0,
        le=100,
        description="Maximum number of records to return",
    ),
    page: Optional[int] = Query(
        default=None,
        gt=0,
        description="Page number (alternative to skip/limit)",
    ),
    page_size: Optional[int] = Query(
        default=None,
        gt=0,
        le=100,
        description="Page size (alternative to skip/limit)",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("store_targets:read")),
):
    resolved_skip = skip
    resolved_limit = limit

    if page is not None and resolved_skip is None:
        p_size = page_size or 20
        resolved_skip = (page - 1) * p_size
        resolved_limit = p_size
    elif page_size is not None and resolved_limit is None:
        resolved_limit = page_size

    effective_store_id = resolve_effective_store_id(
        db,
        current_user,
        store_id,
        cross_store_msg="Access denied: cannot view targets for another store",
        not_found_msg="Store not found",
    )

    staff_scope = (
        None
        if is_tenant_wide_authorized(current_user, db)
        else effective_store_id
    )

    return StoreTargetService.get_targets(
        db=db,
        tenant_id=current_user.tenant_id,
        store_id=effective_store_id,
        status=status,
        period=period,
        target_type=target_type,
        skip=resolved_skip,
        limit=resolved_limit,
        current_user_store_id=staff_scope,
    )


@router.get(
    "/leaderboard",
    response_model=StoreTargetLeaderboardResponse,
    status_code=status.HTTP_200_OK,
    summary="Store Performance Leaderboard",
    description="Ranks stores and targets by achievement percentage to identify top-performing and lagging branches.",
)
def get_store_targets_leaderboard(
    period: Optional[str] = Query(
        default=None,
        description="Filter leaderboard by period (all, daily, weekly, 15_days, monthly, quarterly, yearly)",
    ),
    target_type: Optional[str] = Query(
        default=None,
        description="Filter leaderboard by target type (e.g. Sales, Revenue, Orders)",
    ),
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Filter leaderboard by Store ID",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("store_targets:read")),
):
    effective_store_id = resolve_effective_store_id(
        db,
        current_user,
        store_id,
        cross_store_msg="Access denied: cannot view leaderboard for another store",
        not_found_msg="Store not found",
    )

    return StoreTargetService.get_leaderboard(
        db=db,
        tenant_id=current_user.tenant_id,
        period=period,
        target_type=target_type,
        current_user_store_id=effective_store_id,
    )


@router.get(
    "/summary",
    response_model=StoreTargetSummaryResponse,
    status_code=status.HTTP_200_OK,
    summary="Company-wide Target Overview",
    description="Aggregated organization-level targets snapshot: total targets value, achieved value, overall percentage, and count of lagging/on-track targets.",
)
def get_store_targets_summary(
    period: Optional[str] = Query(
        default=None,
        description="Filter summary by period (all, daily, weekly, 15_days, monthly, quarterly, yearly)",
    ),
    store_id: Optional[int] = Query(
        default=None,
        gt=0,
        description="Filter summary by Store ID",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("store_targets:read")),
):
    effective_store_id = resolve_effective_store_id(
        db,
        current_user,
        store_id,
        cross_store_msg="Access denied: cannot view target summary for another store",
        not_found_msg="Store not found",
    )

    return StoreTargetService.get_targets_summary(
        db=db,
        tenant_id=current_user.tenant_id,
        period=period,
        current_user_store_id=effective_store_id,
    )


@router.get(
    "/{target_id}",
    response_model=StoreTargetResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Store Target",
    description="Retrieves details of a specific store target by its ID.",
)
def get_target(
    target_id: int = Path(
        ...,
        gt=0,
        description="The ID of the store target to retrieve",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("store_targets:read")),
):
    target, _ = _get_authorized_target(db, current_user, target_id)
    return target


@router.put(
    "/{target_id}",
    response_model=StoreTargetResponse,
    status_code=status.HTTP_200_OK,
    summary="Update Store Target",
    description="Updates an existing store target.",
)
def update_target(
    target_id: int = Path(
        ...,
        gt=0,
        description="The ID of the store target to update",
    ),
    data: StoreTargetUpdate = ...,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("store_targets:update")),
):
    _, staff_scope = _get_authorized_target(db, current_user, target_id)

    new_store_id = getattr(data, "store_id", None)

    if new_store_id is not None:
        resolve_authorized_store_id(
            db,
            current_user,
            new_store_id,
            allow_tenant_default=False,
            allow_unscoped_if_tenant_wide=False,
            require_active=False,
            cross_store_msg="Access denied: cannot reassign target to another store",
            not_found_msg="Store not found",
        )

    return StoreTargetService.update_target(
        db=db,
        tenant_id=current_user.tenant_id,
        target_id=target_id,
        data=data,
        current_user_store_id=staff_scope,
    )


@router.patch(
    "/{target_id}",
    response_model=StoreTargetResponse,
    status_code=status.HTTP_200_OK,
    summary="Partial Update Store Target",
    description="Partially updates fields of an existing store target.",
)
def patch_target(
    target_id: int = Path(
        ...,
        gt=0,
        description="The ID of the store target to update",
    ),
    data: StoreTargetUpdate = ...,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("store_targets:update")),
):
    _, staff_scope = _get_authorized_target(db, current_user, target_id)

    new_store_id = getattr(data, "store_id", None)

    if new_store_id is not None:
        resolve_authorized_store_id(
            db,
            current_user,
            new_store_id,
            allow_tenant_default=False,
            allow_unscoped_if_tenant_wide=False,
            require_active=False,
            cross_store_msg="Access denied: cannot reassign target to another store",
            not_found_msg="Store not found",
        )

    return StoreTargetService.update_target(
        db=db,
        tenant_id=current_user.tenant_id,
        target_id=target_id,
        data=data,
        current_user_store_id=staff_scope,
    )


@router.delete(
    "/{target_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete Store Target",
    description="Permanently deletes a store target.",
)
def delete_target(
    target_id: int = Path(
        ...,
        gt=0,
        description="The ID of the store target to delete",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("store_targets:delete")),
):
    _, staff_scope = _get_authorized_target(db, current_user, target_id)

    StoreTargetService.delete_target(
        db=db,
        tenant_id=current_user.tenant_id,
        target_id=target_id,
        current_user_store_id=staff_scope,
    )

    return None


@router.get(
    "/{target_id}/progress",
    response_model=StoreTargetProgressResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Store Target Progress",
    description="Calculates real-time achievement progress against actual sales records for this store target.",
)
def get_target_progress(
    target_id: int = Path(
        ...,
        gt=0,
        description="The ID of the store target",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("store_targets:read")),
):
    _, staff_scope = _get_authorized_target(db, current_user, target_id)

    return StoreTargetService.get_target_progress(
        db=db,
        tenant_id=current_user.tenant_id,
        target_id=target_id,
        current_user_store_id=staff_scope,
    )
