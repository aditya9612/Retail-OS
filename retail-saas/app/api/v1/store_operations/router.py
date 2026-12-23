from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user, require_permission, require_operational_write
from app.models.user import User
from app.schemas.store_operations import (
    CashClosingResponse,
    EODCloseRequest,
    EODCloseResponse,
    EODHistoryResponse,
    EODReopenRequest,
    EODReopenResponse,
    EODReportResponse,
    EODStatusResponse,
    PendingMonitoringResponse,
    SupervisorPINSetRequest,
    SupervisorPINVerifyRequest,
    SupervisorPINVerifyResponse,
)
from app.services.store_operations_service import get_store_operations_service

router = APIRouter(
    prefix="/store-operations",
    tags=["store-operations"],
)


def _get_service(db: Session = Depends(get_db)):
    return get_store_operations_service(db)


# ---------------------------------------------------------------------------
# Supervisor PIN
# ---------------------------------------------------------------------------


@router.post(
    "/supervisor-pin/verify",
    response_model=SupervisorPINVerifyResponse,
    summary="Verify Supervisor PIN",
    description="Verifies a supervisor's 4-6 digit PIN against the given supervisor user. "
    "Used to authorize sensitive store operations such as EOD closing or reopening.",
)
def verify_supervisor_pin(
    payload: SupervisorPINVerifyRequest,
    store_id: Optional[int] = Query(default=None, gt=0, description="Optional store ID context"),
    user: User = Depends(get_current_user),
    service=Depends(_get_service),
):
    from app.core.security import resolve_effective_store_id

    effective_store_id = resolve_effective_store_id(
        service.db,
        user,
        store_id if store_id is not None else payload.store_id,
        cross_store_msg="Access denied: cannot verify supervisor PIN for another store",
    )
    return service.verify_supervisor_pin(
        tenant_id=user.tenant_id,
        supervisor_user_id=payload.supervisor_user_id,
        pin=payload.pin,
        store_id=effective_store_id,
        actor=user,
    )


@router.post(
    "/supervisor-pin/set",
    response_model=SupervisorPINVerifyResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Set / Reset Supervisor PIN",
    description="Sets or resets a supervisor's PIN. Can be performed by a tenant admin/owner "
    "for any supervisor, or by the supervisor for their own PIN.",
)
def set_supervisor_pin(
    payload: SupervisorPINSetRequest,
    user: User = Depends(require_permission("pos:shift_manage")),
    service=Depends(_get_service),
):
    return service.set_supervisor_pin(
        tenant_id=user.tenant_id,
        data=payload,
        actor=user,
    )


# ---------------------------------------------------------------------------
# EOD status
# ---------------------------------------------------------------------------


@router.get(
    "/eod/status",
    response_model=EODStatusResponse,
    summary="Get EOD Status",
    description="Returns the End-of-Day status for a store on a given date, including "
    "shift counts, pending items, and whether EOD can be closed or reopened.",
)
def get_eod_status(
    store_id: Optional[int] = Query(
        default=None, gt=0, description="Store ID (defaults to user's assigned store)"
    ),
    eod_date: Optional[date] = Query(
        default=None, description="EOD date (YYYY-MM-DD). Defaults to today."
    ),
    user: User = Depends(require_permission("pos:shift_manage")),
    service=Depends(_get_service),
):
    from app.core.security import resolve_effective_store_id

    effective_store_id = resolve_effective_store_id(
        service.db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view EOD status for another store",
    )
    return service.get_eod_status(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        eod_date=eod_date,
        actor=user,
    )


# ---------------------------------------------------------------------------
# Cash closing / reconciliation
# ---------------------------------------------------------------------------


@router.get(
    "/cash-closing",
    response_model=CashClosingResponse,
    summary="Daily Cash Closing / Reconciliation",
    description="Returns the daily cash reconciliation for a store: open and closed shifts, "
    "expected vs counted cash, variance, and tender breakdown.",
)
def get_cash_closing(
    store_id: Optional[int] = Query(
        default=None, gt=0, description="Store ID (defaults to user's assigned store)"
    ),
    eod_date: Optional[date] = Query(
        default=None, description="Closing date (YYYY-MM-DD). Defaults to today."
    ),
    user: User = Depends(require_permission("pos:shift_manage")),
    service=Depends(_get_service),
):
    from app.core.security import resolve_effective_store_id

    effective_store_id = resolve_effective_store_id(
        service.db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view cash closing for another store",
    )
    return service.get_cash_closing(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        eod_date=eod_date,
        actor=user,
    )


# ---------------------------------------------------------------------------
# Pending monitoring
# ---------------------------------------------------------------------------


@router.get(
    "/pending-monitoring",
    response_model=PendingMonitoringResponse,
    summary="Pending Refund / Return / Transfer Monitoring",
    description="Lists pending refunds, returns, and store transfers for a store, "
    "to be reviewed before EOD closing.",
)
def get_pending_monitoring(
    store_id: Optional[int] = Query(
        default=None, gt=0, description="Store ID (defaults to user's assigned store)"
    ),
    user: User = Depends(require_permission("pos:shift_manage")),
    service=Depends(_get_service),
):
    from app.core.security import resolve_effective_store_id

    effective_store_id = resolve_effective_store_id(
        service.db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view pending monitoring for another store",
    )
    return service.get_pending_monitoring(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        actor=user,
    )


# ---------------------------------------------------------------------------
# EOD close
# ---------------------------------------------------------------------------


@router.post(
    "/eod/close",
    response_model=EODCloseResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Close End-of-Day (EOD)",
    description="Finalizes the End-of-Day for a store. Requires all shifts to be closed, "
    "valid supervisor PIN verification, optional denomination count validation, and performs cash reconciliation. "
    "Cannot be called if EOD is already closed for the date.",
)
def close_eod(
    payload: EODCloseRequest,
    store_id: Optional[int] = Query(
        default=None, gt=0, description="Store ID (defaults to user's assigned store)"
    ),
    user: User = Depends(require_permission("pos:shift_manage")),
    service=Depends(_get_service),
):
    from app.core.security import resolve_authorized_store_id

    effective_store_id = resolve_authorized_store_id(
        service.db,
        user,
        store_id if store_id is not None else payload.store_id,
        cross_store_msg="Access denied: cannot close EOD for another store",
        allow_tenant_default=True,
    )
    return service.close_eod(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        data=payload,
        actor=user,
    )


# ---------------------------------------------------------------------------
# EOD reopen
# ---------------------------------------------------------------------------


@router.post(
    "/eod/reopen",
    response_model=EODReopenResponse,
    dependencies=[Depends(require_operational_write)],
    summary="Reopen End-of-Day (EOD)",
    description="Reopens a closed EOD for corrections. Requires supervisor PIN verification "
    "and manager/tenant-admin authorization.",
)
def reopen_eod(
    payload: EODReopenRequest,
    store_id: Optional[int] = Query(
        default=None, gt=0, description="Store ID (defaults to user's assigned store)"
    ),
    user: User = Depends(require_permission("pos:shift_manage")),
    service=Depends(_get_service),
):
    from app.core.security import resolve_authorized_store_id

    effective_store_id = resolve_authorized_store_id(
        service.db,
        user,
        store_id if store_id is not None else payload.store_id,
        cross_store_msg="Access denied: cannot reopen EOD for another store",
        allow_tenant_default=True,
    )
    return service.reopen_eod(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        eod_date=payload.eod_date,
        data=payload,
        actor=user,
    )


# ---------------------------------------------------------------------------
# EOD history & report
# ---------------------------------------------------------------------------


@router.get(
    "/eod/history",
    response_model=EODHistoryResponse,
    summary="List EOD Closing History",
    description="Lists historical End-of-Day closing records with optional store, status, and date-range filters.",
)
def list_eod_history(
    store_id: Optional[int] = Query(default=None, gt=0, description="Filter by Store ID"),
    date_from: Optional[date] = Query(default=None, description="Start EOD date (YYYY-MM-DD)"),
    date_to: Optional[date] = Query(default=None, description="End EOD date (YYYY-MM-DD)"),
    status: Optional[str] = Query(default=None, description="Filter by status: open, closed, reopened"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(require_permission("pos:shift_manage")),
    service=Depends(_get_service),
):
    from app.core.security import resolve_effective_store_id

    effective_store_id = resolve_effective_store_id(
        service.db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view EOD history for another store",
    )
    return service.get_eod_history(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        date_from=date_from,
        date_to=date_to,
        status=status,
        page=page,
        page_size=page_size,
        actor=user,
    )


@router.get(
    "/eod-report",
    response_model=EODReportResponse,
    summary="EOD Report",
    description="Returns a complete End-of-Day report combining cash closing, pending "
    "monitoring, and EOD status for a store on a given date.",
)
def get_eod_report(
    store_id: Optional[int] = Query(
        default=None, gt=0, description="Store ID (defaults to user's assigned store)"
    ),
    eod_date: Optional[date] = Query(
        default=None, description="EOD date (YYYY-MM-DD). Defaults to today."
    ),
    user: User = Depends(require_permission("pos:shift_manage")),
    service=Depends(_get_service),
):
    from app.core.security import resolve_effective_store_id

    effective_store_id = resolve_effective_store_id(
        service.db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view EOD report for another store",
    )
    return service.get_eod_report(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        eod_date=eod_date,
        actor=user,
    )


@router.get(
    "/eod-report/export",
    summary="Export EOD Report CSV",
    description="Downloads the Store End-of-Day financial report (cash reconciliation, shifts, and pending items) as a CSV file.",
)
def export_eod_report_csv(
    store_id: Optional[int] = Query(
        default=None, gt=0, description="Store ID (defaults to user's assigned store)"
    ),
    eod_date: Optional[date] = Query(
        default=None, description="EOD date (YYYY-MM-DD). Defaults to today."
    ),
    user: User = Depends(require_permission("pos:shift_manage")),
    service=Depends(_get_service),
):
    from app.core.security import resolve_effective_store_id

    effective_store_id = resolve_effective_store_id(
        service.db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot export EOD report for another store",
    )
    return service.export_eod_report_csv(
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
        eod_date=eod_date,
        actor=user,
    )
