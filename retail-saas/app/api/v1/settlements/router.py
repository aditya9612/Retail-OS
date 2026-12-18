from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import (
    get_current_user,
    require_operational_write,
    require_permission,
)
from app.models.user import User
from app.services.settlement_service import get_settlement_service


router = APIRouter(
    prefix="/settlements",
    tags=["settlements"],
)


@router.get(
    "/dashboard",
    summary="Settlement Reconciliation Dashboard",
    description="Returns overview of all gateway settlements, pending items, and variance alerts.",
)
def get_settlement_dashboard(
    user: User = Depends(require_permission("settlements:read")),
    service=Depends(get_settlement_service),
):
    return service.get_reconciliation_dashboard()


@router.get(
    "/pending",
    summary="List Pending Settlements",
    description="Returns all settlements with pending or variance status.",
)
def get_pending_settlements(
    user: User = Depends(require_permission("settlements:read")),
    service=Depends(get_settlement_service),
):
    return {"settlements": service.get_pending_settlements()}


@router.post(
    "/reconcile",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Reconcile Gateway Settlement",
    description="Creates or updates a settlement record for a gateway on a specific date.",
)
def reconcile_gateway(
    gateway_id: int = Query(..., gt=0),
    settlement_date: Optional[date] = Query(default=None),
    gateway_reference: Optional[str] = Query(default=None),
    expected_amount: Optional[Decimal] = Query(default=None, gt=0),
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_permission("settlements:create")),
    service=Depends(get_settlement_service),
):
    if settlement_date is None:
        settlement_date = date.today() - timedelta(days=1)

    settlement = service.reconcile_gateway(
        gateway_id=gateway_id,
        settlement_date=settlement_date,
        gateway_reference=gateway_reference,
        expected_amount=expected_amount,
        store_id=store_id,
        user=user,
    )

    return {
        "success": True,
        "settlement": {
            "id": settlement.id,
            "settlement_date": settlement.settlement_date.isoformat(),
            "gateway_id": settlement.gateway_id,
            "total_amount": float(settlement.total_amount),
            "status": settlement.status,
            "reference_no": settlement.reference_no,
            "variance": float(settlement.charges) if settlement.charges else 0,
        },
    }


@router.post(
    "/auto-reconcile",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_operational_write)],
    summary="Auto-Reconcile All Gateways",
    description="Automatically reconciles all active gateways for a given date.",
)
def auto_reconcile(
    settlement_date: Optional[date] = Query(default=None),
    user: User = Depends(require_permission("settlements:create")),
    service=Depends(get_settlement_service),
):
    if settlement_date is None:
        settlement_date = date.today() - timedelta(days=1)

    settlements = service.auto_reconcile_daily(settlement_date, user)

    return {
        "success": True,
        "reconciled_count": len(settlements),
        "settlements": [
            {
                "id": s.id,
                "settlement_date": s.settlement_date.isoformat(),
                "gateway_id": s.gateway_id,
                "store_id": s.store_id,
                "total_amount": float(s.total_amount),
                "status": s.status,
                "variance": float(s.charges) if s.charges else 0,
            }
            for s in settlements
        ],
    }


@router.get(
    "/report",
    summary="Settlement Report",
    description="Returns detailed settlement report for a date range.",
)
def get_settlement_report(
    start_date: date = Query(...),
    end_date: date = Query(...),
    gateway_id: Optional[int] = Query(default=None, gt=0),
    store_id: Optional[int] = Query(default=None, gt=0),
    status: Optional[str] = Query(default=None),
    user: User = Depends(require_permission("settlements:read")),
    service=Depends(get_settlement_service),
):
    return {"settlements": service.get_settlement_report(start_date, end_date, gateway_id, store_id, status)}


@router.post(
    "/{settlement_id}/complete",
    dependencies=[Depends(require_operational_write)],
    summary="Mark Settlement Completed",
    description="Marks a settlement as completed with optional reference number.",
)
def complete_settlement(
    settlement_id: int,
    reference_no: Optional[str] = Query(default=None),
    settled_at: Optional[datetime] = Query(default=None),
    user: User = Depends(require_permission("settlements:update")),
    service=Depends(get_settlement_service),
):
    settlement = service.mark_settlement_completed(
        settlement_id=settlement_id,
        reference_no=reference_no,
        settled_at=settled_at,
        user=user,
    )

    return {
        "success": True,
        "settlement": {
            "id": settlement.id,
            "status": settlement.status,
            "settled_at": settlement.settled_at.isoformat() if settlement.settled_at else None,
            "reference_no": settlement.reference_no,
        },
    }


@router.get(
    "/gateway/{gateway_id}/summary",
    summary="Gateway Transaction Summary",
    description="Returns transaction summary for a gateway over a date range.",
)
def get_gateway_summary(
    gateway_id: int,
    start_date: date = Query(...),
    end_date: date = Query(...),
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_permission("settlements:read")),
    service=Depends(get_settlement_service),
):
    return service.get_gateway_summary(gateway_id, start_date, end_date, store_id)


@router.get(
    "/gateway/{gateway_id}/transactions",
    summary="Gateway Transactions",
    description="Returns individual transactions for a gateway on a specific date.",
)
def get_gateway_transactions(
    gateway_id: int,
    settlement_date: date = Query(...),
    store_id: Optional[int] = Query(default=None, gt=0),
    user: User = Depends(require_permission("settlements:read")),
    service=Depends(get_settlement_service),
):
    return {"transactions": service.get_gateway_transactions(gateway_id, settlement_date, settlement_date, store_id)}