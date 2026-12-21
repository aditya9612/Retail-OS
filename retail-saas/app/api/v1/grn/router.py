from datetime import date, datetime
import re
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Path, Query, Response, status
from fastapi.responses import HTMLResponse

from sqlalchemy.orm import Session

from app.core.exceptions import AppException
from app.core.database import get_db
from app.core.pdf_utils import render_pdf_or_preview
from app.core.security import require_operational_write, require_permission
from app.models.user import User
from app.schemas.common import ListWithCountsResponse
from app.schemas.grn import (
    GRNCounts,
    GRNCreate,
    GRNDeleteResponse,
    GRNHistoryResponse,
    GRNQualityCheckRequest,
    GRNRejectRequest,
    GRNResponse,
    GRNStatsResponse,
    GRNUpdate,
    validate_damage_reason, validate_rejection_reason_strict,
)
from app.services.grn_service import GRNService


router = APIRouter(
    prefix="/grn",
    tags=["grn"],
)


@router.post(
    "",
    response_model=GRNResponse,
    status_code=201,
    dependencies=[Depends(require_operational_write)],
)
def create_grn(
    data: GRNCreate,
    user: User = Depends(require_permission("grn:create")),
    db: Session = Depends(get_db),
):
    return GRNService(db).create(
        tenant_id=user.tenant_id,
        data=data,
        user_id=user.id,
        user=user,
    )


@router.get(
    "",
    response_model=ListWithCountsResponse[GRNResponse, GRNCounts],
)
def list_grn(
    purchase_order_id: Optional[int] = Query(None, description="Filter by purchase order ID"),
    warehouse_id: Optional[int] = Query(None, description="Filter by warehouse ID"),
    store_id: Optional[int] = Query(None, description="Filter by store ID"),
    supplier_id: Optional[int] = Query(None, description="Filter by supplier ID"),
    status: Optional[str] = Query(None, description="Filter by GRN status (pending, received, rejected)"),
    search: Optional[str] = Query(None, description="Search by GRN number, invoice, PO number, or remarks"),
    from_date: Optional[date] = Query(None, description="Filter from creation date (YYYY-MM-DD)"),
    to_date: Optional[date] = Query(None, description="Filter to creation date (YYYY-MM-DD)"),
    page: Optional[int] = Query(None, ge=1, description="Page number"),
    page_size: Optional[int] = Query(None, ge=1, le=500, description="Items per page"),
    skip: Optional[int] = Query(None, ge=0, description="Skip items"),
    limit: Optional[int] = Query(None, ge=1, le=500, description="Limit items"),
    user: User = Depends(require_permission("grn:read")),
    db: Session = Depends(get_db),
):
    return GRNService(db).list_with_counts(
        tenant_id=user.tenant_id,
        purchase_order_id=purchase_order_id,
        warehouse_id=warehouse_id,
        store_id=store_id,
        supplier_id=supplier_id,
        status=status,
        search=search,
        from_date=from_date,
        to_date=to_date,
        page=page,
        page_size=page_size,
        skip=skip,
        limit=limit,
        user=user,
    )


@router.get(
    "/stats",
    response_model=GRNStatsResponse,
)
def grn_stats(
    store_id: Optional[int] = Query(None, gt=0, description="Filter GRN stats by store ID"),
    user: User = Depends(require_permission("grn:read")),
    db: Session = Depends(get_db),
):
    return GRNService(db).stats(tenant_id=user.tenant_id, store_id=store_id, user=user)


@router.get(
    "/export",
)
def export_grn(
    from_date: Optional[date] = Query(None, description="Filter from date (YYYY-MM-DD)"),
    to_date: Optional[date] = Query(None, description="Filter to date (YYYY-MM-DD)"),
    status: Optional[str] = Query(None, description="Filter by status"),
    store_id: Optional[int] = Query(None, gt=0, description="Filter by store ID"),
    user: User = Depends(require_permission("grn:read")),
    db: Session = Depends(get_db),
):
    csv_content = GRNService(db).export_csv(
        tenant_id=user.tenant_id,
        from_date=from_date,
        to_date=to_date,
        status=status,
        store_id=store_id,
        user=user,
    )
    filename = f"grn_export_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/{grn_id}",
    response_model=GRNResponse,
)
def get_grn(
    grn_id: int,
    user: User = Depends(require_permission("grn:read")),
    db: Session = Depends(get_db),
):
    return GRNService(db).get(
        tenant_id=user.tenant_id,
        grn_id=grn_id,
        user=user,
    )


@router.put(
    "/{grn_id}",
    response_model=GRNResponse,
    dependencies=[Depends(require_operational_write)],
)
def update_grn(
    grn_id: int,
    data: GRNUpdate,
    user: User = Depends(require_permission("grn:create")),
    db: Session = Depends(get_db),
):
    return GRNService(db).update(
        tenant_id=user.tenant_id,
        grn_id=grn_id,
        data=data,
        user_id=user.id,
        user=user,
    )


@router.post(
    "/{grn_id}/quality-check",
    response_model=GRNResponse,
    dependencies=[Depends(require_operational_write)],
)
def quality_check_grn(
    grn_id: int,
    data: GRNQualityCheckRequest,
    user: User = Depends(require_permission("grn:create")),
    db: Session = Depends(get_db),
):
    return GRNService(db).quality_check(
        tenant_id=user.tenant_id,
        grn_id=grn_id,
        data=data,
        user=user,
    )


@router.post(
    "/{grn_id}/receive",
    response_model=GRNResponse,
    dependencies=[Depends(require_operational_write)],
)
def receive_grn(
    grn_id: int,
    user: User = Depends(require_permission("grn:create")),
    db: Session = Depends(get_db),
):
    return GRNService(db).receive(
        tenant_id=user.tenant_id,
        grn_id=grn_id,
        user_id=user.id,
        user=user,
    )


@router.post(
    "/{grn_id}/reject",
    response_model=GRNResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Reject GRN",
    description="Rejects a Goods Received Note with a mandatory rejection reason provided in the query parameter.",
)
def reject_grn(
    grn_id: int = Path(
        ...,
        gt=0,
        description="GRN ID must be a positive integer",
    ),
    reason: str = Query(
        ...,
        min_length=3,
        max_length=1000,
        description="Rejection reason is required to reject a Goods Received Note (GRN)",
    ),
    user: User = Depends(require_permission("grn:create")),
    db: Session = Depends(get_db),
):
    cleaned_q = reason.strip()
    if not cleaned_q:
        raise AppException("Rejection reason cannot be empty or whitespace", status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)
    try:
        validate_rejection_reason_strict(cleaned_q)
    except ValueError as e:
        raise AppException(str(e), status_code=status.HTTP_422_UNPROCESSABLE_ENTITY)

    return GRNService(db).reject(
        tenant_id=user.tenant_id,
        grn_id=grn_id,
        reason=cleaned_q,
        user_id=user.id,
        user=user,
    )


@router.delete(
    "/{grn_id}",
    response_model=GRNDeleteResponse,
    dependencies=[Depends(require_operational_write)],
)
def delete_grn(
    grn_id: int,
    user: User = Depends(require_permission("grn:delete")),
    db: Session = Depends(get_db),
):
    return GRNService(db).delete(
        tenant_id=user.tenant_id,
        grn_id=grn_id,
        user=user,
    )


@router.get(
    "/{grn_id}/history",
    response_model=GRNHistoryResponse,
)
def grn_history(
    grn_id: int,
    user: User = Depends(require_permission("grn:read")),
    db: Session = Depends(get_db),
):
    return GRNService(db).history(
        tenant_id=user.tenant_id,
        grn_id=grn_id,
        user=user,
    )


@router.get(
    "/{grn_id}/print-slip",
    response_class=HTMLResponse,
)
def print_grn_slip(
    grn_id: int,
    user: User = Depends(require_permission("grn:read")),
    db: Session = Depends(get_db),
):
    html_content = GRNService(db).generate_slip_html(
        tenant_id=user.tenant_id,
        grn_id=grn_id,
        user=user,
    )
    return HTMLResponse(content=html_content)


@router.get(
    "/{grn_id}/download-pdf",
    summary="Download or Preview GRN (PDF, Excel, CSV)",
    description=(
        "Exports Goods Received Note document. "
        "Supports 'pdf' (default), 'excel' (.xlsx formatted workbook), "
        "or 'csv' formats via the `format` query parameter. "
        "Delivery mode can be `download` (attachment), `preview` (inline PNG preview), "
        "or `view` (inline PDF). "
        "Requires 'grn:read' permission."
    ),
    responses={
        200: {
            "content": {
                "application/pdf": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}, "description": "Visual document PNG preview for Swagger UI / browser"},
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {},
                "text/csv": {},
            },
            "description": "Rendered Goods Received Note document stream.",
        }
    },
)
def download_grn_pdf(
    grn_id: int = Path(
        ...,
        gt=0,
        description="GRN ID must be a positive integer",
    ),
    format: Literal["pdf", "excel", "csv"] = Query(default="pdf", description="Export format: 'pdf', 'excel', or 'csv'"),
    mode: Literal["download", "preview", "view"] = Query("download", description="'preview' for PNG preview, 'view' for inline PDF, 'download' for file attachment"),
    user: User = Depends(require_permission("grn:read")),
    db: Session = Depends(get_db),
):
    grn_service = GRNService(db)
    grn = grn_service.get(user.tenant_id, grn_id, user=user)
    disposition = "inline" if mode in ("preview", "view") else "attachment"

    if format == "pdf":
        file_bytes = grn_service.generate_pdf(tenant_id=user.tenant_id, grn_id=grn_id, user=user, grn=grn)
        return render_pdf_or_preview(
            pdf_content=file_bytes,
            filename_base=grn.grn_number,
            mode=mode,
        )
    elif format == "excel":
        file_bytes = grn_service.generate_excel(tenant_id=user.tenant_id, grn_id=grn_id, user=user, grn=grn)
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"
        disposition = "attachment"
    elif format == "csv":
        file_bytes = grn_service.generate_single_csv(tenant_id=user.tenant_id, grn_id=grn_id, user=user, grn=grn)
        media_type = "text/csv; charset=utf-8"
        ext = "csv"
    else:
        raise AppException(f"Unsupported export format '{format}'. Choose from: pdf, excel, csv")

    safe_base = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(grn.grn_number or f"GRN-{grn_id}")).strip("_") or f"GRN-{grn_id}"
    filename = f"{safe_base}.{ext}"
    return Response(
        content=file_bytes,
        media_type=media_type,
        headers={
            "Content-Disposition": f"{disposition}; filename={filename}",
            "X-Content-Type-Options": "nosniff",
        },
    )

