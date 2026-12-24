from datetime import date, datetime, timedelta, timezone
import re
from typing import Optional, Union, Literal
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import NotFoundException
from app.core.pdf_utils import render_pdf_or_preview
from app.core.security import require_operational_write, require_permission, resolve_effective_store_id
from app.models.user import User
from app.models.customer import Customer
from app.utils.public_links import verify_public_document_token
from app.schemas.common import ListWithCountsResponse
from app.schemas.customer import (
    CustomerCounts,
    CustomerCreate,
    CustomerResponse,
    CustomerStatsResponse,
    CustomerUpdate,
    CustomerExportStatus,
    CustomerExportFormat,
    MessageResponse,
    SubResourceNoDataResponse,
    CustomerOrdersResponse,
    validate_customer_name,
    WalletCreditRequest,
    WalletDebitRequest,
    WalletResponse,
    WalletTransactionResponse,
    WalletOperationResponse,
    LoyaltyAddPointsRequest,
    LoyaltyEarnRequest,
    LoyaltyRedeemRequest,
    LoyaltyResponse,
    LoyaltyUpdateRequest,
    LoyaltyDeleteResponse,
    LoyaltyStatsResponse,
    LoyaltyCustomerListResponse,
    LoyaltySettingsResponse,
    LoyaltySettingsUpdate,
    CUSTOMER_FORBIDDEN_TEXT_SYMBOLS,
    CommunicationCreate,
    CommunicationResponse,
    ReferralCreate,
    ReferralResponse,
    CustomerNoteCreate,
    CustomerNoteResponse,
    CampaignSendRequest,
    CampaignSendResponse,
    TopCustomerResponse,
    RetentionResponse,
    LifetimeValueResponse,
    LoyaltyReportResponse,
    CustomerStatusUpdate,
    CustomerListResponse,
    CustomerReferralListResponse,
    CustomerCommunicationListResponse,
    TopCustomerListResponse,
    LifetimeValueListResponse,
    LoyaltyReportListResponse,
    CreditLimitUpdateRequest,
    CustomerPaymentRequest,
    CustomerLedgerEntryResponse,
    CustomerLedgerStatementResponse,
    CustomerDeleteResponse,
    SendLedgerPdfResponse,
)
from app.services.customer_service import (
    fetch_customers,
    fetch_customers_with_counts,
    fetch_customer_stats,
    CustomerService,
)
from app.services.order_service import OrderService

router = APIRouter(prefix="/customers", tags=["customers"])


@router.get("", response_model=ListWithCountsResponse[CustomerResponse, CustomerCounts])
def list_customers(
    name: Optional[str] = Query(None, min_length=2, max_length=100),
    mobile: Optional[str] = Query(None, pattern=r"^[6-9]\d{9}$"),
    segment: Optional[str] = Query(
        None,
        pattern=r"^(new|regular|vip|whatsapp|inactive)$"
    ),
    status: Optional[str] = Query(
        None,
        pattern=r"^(active|inactive|blocked)$"
    ),
    search: Optional[str] = Query(None),
    store_id: Optional[int] = Query(None, gt=0, description="Filter customers by store ID"),
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    if name is not None:
        name_clean = name.strip()
        if not name_clean:
            raise HTTPException(status_code=422, detail="Name filter cannot be empty or whitespace")
        try:
            validate_customer_name(name_clean)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        name = name_clean

    if mobile is not None:
        mobile_clean = mobile.strip()
        if not mobile_clean:
            raise HTTPException(status_code=422, detail="Mobile filter cannot be empty or whitespace")
        if not re.fullmatch(r"^[6-9]\d{9}$", mobile_clean):
            raise HTTPException(status_code=422, detail="Mobile number must follow ^[6-9]\\d{9}$")
        mobile = mobile_clean

    if search is not None:
        search_clean = search.strip()
        if not search_clean:
            raise HTTPException(status_code=422, detail="Search query cannot be empty or whitespace")
        search = search_clean

    if status is not None:
        status_clean = status.strip()
        if not status_clean:
            raise HTTPException(status_code=422, detail="Status filter cannot be empty or whitespace")
        if status_clean not in ("active", "inactive", "blocked"):
            raise HTTPException(status_code=422, detail="Invalid status filter")
        status = status_clean

    if segment is not None:
        segment_clean = segment.strip()
        if not segment_clean:
            raise HTTPException(status_code=422, detail="Segment filter cannot be empty or whitespace")
        if segment_clean not in ("new", "regular", "vip", "whatsapp", "inactive"):
            raise HTTPException(status_code=422, detail="Invalid segment filter")
        segment = segment_clean

    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view customers for another store",
    )
    result = fetch_customers_with_counts(
        db=db,
        tenant_id=user.tenant_id,
        name=name,
        mobile=mobile,
        segment=segment,
        status=status,
        search=search,
        page=page,
        page_size=page_size,
        store_id=effective_store_id,
    )

    if (name is not None or search is not None) and not result["items"]:
        term = name if name is not None else search
        raise HTTPException(
            status_code=404,
            detail=f"No customer found matching '{term}'"
        )

    return result


@router.get("/stats", response_model=CustomerStatsResponse)
def customer_stats(
    store_id: Optional[int] = Query(None, gt=0, description="Filter customer stats by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        user,
        store_id,
        cross_store_msg="Access denied: cannot view customer stats for another store",
    )
    return fetch_customer_stats(
        db=db,
        tenant_id=user.tenant_id,
        store_id=effective_store_id,
    )


@router.post("", response_model=CustomerResponse, status_code=201)
def create_customer(
    data: CustomerCreate,
    store_id: Optional[int] = Query(None, gt=0, description="Optional store ID to assign this customer to"),
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).create_customer(
        user.tenant_id,
        data,
        user=user,
        store_id=store_id,
    )


@router.get(
    "/wallet/{customer_id}",
    response_model=WalletResponse,
)
def get_wallet(
    customer_id: int = Path(..., gt=0),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_wallet(
        user.tenant_id,
        customer_id,
        user=user,
        store_id=store_id,
    )


@router.post(
    "/wallet/credit",
    response_model=WalletOperationResponse,
    dependencies=[Depends(require_operational_write)],
)
def credit_wallet(
    data: WalletCreditRequest,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).credit_wallet(
        user.tenant_id,
        data,
        user=user,
    )


@router.post(
    "/wallet/debit",
    response_model=WalletOperationResponse,
    dependencies=[Depends(require_operational_write)],
)
def debit_wallet(
    data: WalletDebitRequest,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).debit_wallet(
        user.tenant_id,
        data,
        user=user,
    )


@router.get(
    "/wallet/transactions/{customer_id}",
    response_model=Union[list[WalletTransactionResponse], SubResourceNoDataResponse],
)
def wallet_transactions(
    customer_id: int = Path(..., gt=0),
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_wallet_transactions(
        user.tenant_id,
        customer_id,
        page=page,
        page_size=page_size,
        user=user,
        store_id=store_id,
    )


IST_TIMEZONE = timezone(timedelta(hours=5, minutes=30))


@router.get(
    "/birthdays",
    response_model=Union[list[CustomerResponse], SubResourceNoDataResponse],
    summary="Birthday Customers",
    description=(
        "Retrieves customers celebrating birthdays for wishes. "
        "Optionally pass `customer_id` to retrieve a specific customer's birthday record. "
        "If neither `customer_id`, `month`, nor `day` is provided, defaults to today's IST date "
        "ordered with the latest customer entry first. "
        "Provide `month` alone (1-12) for the full month's birthdays, or both `month` and `day` "
        "for a specific calendar date. Passing `day` without `month` is rejected (422)."
    ),
)
def birthday_customers(
    customer_id: Optional[int] = Query(
        None,
        gt=0,
        description="Optional customer ID to check/retrieve a specific customer's birthday.",
    ),
    month: Optional[int] = Query(None, ge=1, le=12, description="Month (1-12). Optional; defaults to today's IST date when omitted with day and customer_id."),
    day: Optional[int] = Query(None, ge=1, le=31, description="Day of month (1-31). Requires `month` to be provided."),
    store_id: Optional[int] = Query(None, gt=0, description="Filter birthday customers by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    if day is not None and month is None:
        raise HTTPException(
            status_code=422,
            detail="Month is required when day is provided",
        )

    if customer_id is None and month is None and day is None:
        today_ist = datetime.now(IST_TIMEZONE).date()
        target_month = today_ist.month
        target_day = today_ist.day
    else:
        target_month = month
        target_day = day

    return CustomerService(db).get_birthday_customers(
        tenant_id=user.tenant_id,
        month=target_month,
        day=target_day,
        customer_id=customer_id,
        store_id=store_id,
        user=user,
    )


@router.post(
    "/referrals",
    response_model=ReferralResponse,
    include_in_schema=False,
)
def create_referral(
    data: ReferralCreate,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).create_referral(
        user.tenant_id,
        data,
        user=user,
    )


@router.get(
    "/referrals",
    response_model=CustomerReferralListResponse,
)
def get_referrals(
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    store_id: Optional[int] = Query(None, gt=0, description="Filter referrals by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    referrals = CustomerService(db).get_referrals(
        user.tenant_id,
        page=page,
        page_size=page_size,
        store_id=store_id,
        user=user,
    )
    return {
        "success": True,
        "message": "Referrals retrieved successfully" if referrals else "No referrals found",
        "data": referrals,
    }


@router.get(
    "/communications",
    response_model=CustomerCommunicationListResponse,
)
def get_communications(
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    store_id: Optional[int] = Query(None, gt=0, description="Filter communications by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    comms = CustomerService(db).get_communications(
        user.tenant_id,
        page=page,
        page_size=page_size,
        store_id=store_id,
        user=user,
    )
    return {
        "success": True,
        "message": "Communications retrieved successfully" if comms else "No communications found",
        "data": comms,
    }


@router.post(
    "/notes",
    response_model=CustomerNoteResponse,
)
def create_note(
    data: CustomerNoteCreate,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).create_note(
        user.tenant_id,
        data,
        user_id=user.id,
        user=user,
    )


@router.get(
    "/notes",
    response_model=Union[list[CustomerNoteResponse], SubResourceNoDataResponse],
    include_in_schema=False,
)
def get_notes(
    customer_id: Optional[int] = Query(None, gt=0, deprecated=True, description="Deprecated: Use GET /customers/notes/{customer_id} instead"),
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    store_id: Optional[int] = Query(None, gt=0, description="Filter notes by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_notes(
        user.tenant_id,
        customer_id,
        page=page,
        page_size=page_size,
        store_id=store_id,
        user=user,
    )


@router.get(
    "/notes/{customer_id}",
    response_model=Union[list[CustomerNoteResponse], SubResourceNoDataResponse],
)
def get_notes_by_customer_id(
    customer_id: int = Path(..., gt=0),
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_notes(
        user.tenant_id,
        customer_id,
        page=page,
        page_size=page_size,
        store_id=store_id,
        user=user,
    )


@router.get(
    "/export-directory",
    summary="Export Complete Customer Directory",
    description=(
        "Exports the tenant customer directory filtered by status ('all', 'active', 'inactive') "
        "as either an analytical Excel workbook (.xlsx) or a branded PDF document (.pdf). "
        "When `mode='preview'`, returns an inline visual PNG preview (`image/png`) rendered for Swagger UI / browser "
        "for both 'excel' and 'pdf' formats. Features customer contact details, loyalty points, and account status. "
        "Requires 'customers:read' permission."
    ),
    responses={
        200: {
            "content": {
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {},
                "application/pdf": {},
                "image/png": {
                    "schema": {"type": "string", "format": "binary"},
                    "description": "Visual document PNG preview for Swagger UI / browser",
                },
            },
            "description": "Exported Customer Directory file stream (Excel, PDF, or inline PNG preview).",
        }
    },
)
def export_directory(
    status: CustomerExportStatus = Query(
        ...,
        description="Customer status filter (required: 'all', 'active', 'inactive')"
    ),
    format: CustomerExportFormat = Query(
        ...,
        description="Export format (required: 'excel', 'pdf')"
    ),
    mode: Literal["download", "preview"] = Query(
        default="download",
        description="Delivery mode: 'download' (attachment) or 'preview' (visual PNG preview in Swagger UI / browser)",
    ),
    store_id: Optional[int] = Query(None, gt=0, description="Filter exported customers by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db)
):
    service = CustomerService(db)

    if mode == "preview" and format.value != "pdf":
        png_bytes = service.export_directory_preview_png(
            tenant_id=user.tenant_id,
            status=status.value,
            format=format.value,
            store_id=store_id,
            user=user,
        )
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                "Content-Disposition": "inline; filename=customer_directory.png",
                "X-Document-Preview-Type": "Visual-PNG-Preview",
                "X-Content-Type-Options": "nosniff",
            },
        )

    file = service.export_directory(
        tenant_id=user.tenant_id,
        status=status.value,
        format=format.value,
        store_id=store_id,
        user=user,
    )

    if format.value == "excel":
        return StreamingResponse(
            file,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": "attachment; filename=customer_directory.xlsx",
                "X-Content-Type-Options": "nosniff",
            }
        )

    return render_pdf_or_preview(
        pdf_content=file,
        filename_base="customer_directory",
        mode=mode,
    )


@router.get(
    "/loyalty/stats",
    response_model=LoyaltyStatsResponse,
    summary="Get overall loyalty program statistics",
    description="Retrieves aggregated loyalty KPIs including active members, points in circulation, liability, and monthly redemption metrics.",
)
def get_loyalty_stats(
    store_id: Optional[int] = Query(None, gt=0, description="Filter loyalty stats by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    stats_data = CustomerService(db).get_loyalty_stats(
        user.tenant_id,
        store_id=store_id,
        user=user,
    )
    return LoyaltyStatsResponse(
        success=True,
        message="Loyalty statistics retrieved successfully",
        data=stats_data,
    )


@router.get(
    "/loyalty",
    response_model=LoyaltyCustomerListResponse,
    summary="List customers with loyalty points",
    description="Returns a paginated list of customers and their loyalty status.",
)
def list_loyalty_customers(
    page: Optional[int] = Query(1, ge=1, description="Page number starting at 1"),
    page_size: Optional[int] = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    search: Optional[str] = Query(None, description="Search by name, phone, or email"),
    min_points: Optional[int] = Query(None, ge=0, description="Filter by minimum loyalty points"),
    store_id: Optional[int] = Query(None, gt=0, description="Filter loyalty customers by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    if search is not None:
        search_clean = search.strip()
        if re.search(r"<\s*script|javascript\s*:|onload\s*=", search_clean, re.IGNORECASE):
            raise HTTPException(status_code=422, detail="Search query contains invalid script content")
        if any(c in CUSTOMER_FORBIDDEN_TEXT_SYMBOLS for c in search_clean):
            raise HTTPException(status_code=422, detail="Search query contains invalid special characters")
    res = CustomerService(db).list_loyalty_customers(
        user.tenant_id,
        page=page or 1,
        page_size=page_size or 20,
        search=search,
        min_points=min_points,
        store_id=store_id,
        user=user,
    )
    return LoyaltyCustomerListResponse(**res)


@router.get(
    "/loyalty/settings",
    response_model=LoyaltySettingsResponse,
    summary="Get Loyalty Settings",
    description="Returns store/tenant loyalty earn and redemption conversion rules.",
)
def get_loyalty_settings(
    store_id: Optional[int] = Query(None, gt=0, description="Optional Store ID for store-level overrides"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_loyalty_settings(
        user.tenant_id,
        store_id=store_id,
        user=user,
    )


@router.put(
    "/loyalty/settings",
    response_model=LoyaltySettingsResponse,
    summary="Update Loyalty Settings",
    description="Configures loyalty earn/redeem conversion rules for the tenant or a specific store.",
)
def update_loyalty_settings(
    data: LoyaltySettingsUpdate,
    user: User = Depends(require_permission("customers:update")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).update_loyalty_settings(
        user.tenant_id,
        data=data,
        user=user,
    )


@router.get("/{customer_id}", response_model=CustomerResponse)
def get_customer(
    customer_id: int = Path(..., gt=0),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_customer(user.tenant_id, customer_id, user=user, store_id=store_id)


@router.put("/{customer_id}", response_model=CustomerResponse)
def update_customer(
    customer_id: int = Path(..., gt=0),
    data: CustomerUpdate = ...,
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:update")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).update_customer(
        user.tenant_id,
        customer_id,
        data,
        user=user,
        store_id=store_id,
    )


@router.delete(
    "/{customer_id}",
    response_model=CustomerDeleteResponse,
)
def delete_customer(
    customer_id: int = Path(..., gt=0),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:delete")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).delete_customer(
        user.tenant_id,
        customer_id,
        user=user,
        store_id=store_id,
    )


@router.get(
    "/{customer_id}/orders",
    response_model=CustomerOrdersResponse,
)
def customer_orders(
    customer_id: int = Path(..., gt=0),
    store_id: Optional[int] = Query(None, gt=0, description="Filter orders by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    CustomerService(db).get_customer(user.tenant_id, customer_id, user=user, store_id=store_id)
    return OrderService(db).get_customer_history(
        user.tenant_id,
        customer_id,
        store_id=store_id,
        user=user,
    )


@router.post("/{customer_id}/loyalty", response_model=LoyaltyResponse)
def add_loyalty(
    customer_id: int = Path(..., gt=0),
    data: LoyaltyAddPointsRequest = ...,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).add_loyalty_points(user.tenant_id, customer_id, data.points, user=user)


@router.post(
    "/loyalty/earn",
    response_model=LoyaltyResponse,
)
def earn_loyalty(
    data: LoyaltyEarnRequest,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).earn_loyalty_points(
        user.tenant_id,
        data,
        user=user,
    )


@router.post(
    "/loyalty/redeem",
    response_model=LoyaltyResponse,
)
def redeem_loyalty(
    data: LoyaltyRedeemRequest,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).redeem_loyalty_points(
        user.tenant_id,
        data,
        user=user,
    )


@router.get(
    "/{customer_id}/loyalty",
    response_model=LoyaltyResponse,
)
def get_loyalty(
    customer_id: int = Path(..., gt=0),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_loyalty(
        user.tenant_id,
        customer_id,
        user=user,
        store_id=store_id,
    )


@router.get(
    "/{customer_id}/loyalty/history",
    response_model=Union[list[LoyaltyResponse], SubResourceNoDataResponse],
)
def get_loyalty_history(
    customer_id: int = Path(..., gt=0),
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_loyalty_history(
        user.tenant_id,
        customer_id,
        page=page,
        page_size=page_size,
        user=user,
        store_id=store_id,
    )


@router.put(
    "/{customer_id}/loyalty",
    response_model=LoyaltyResponse,
    summary="Update customer loyalty balance",
    description="Adjusts or updates a customer's loyalty points balance with a validated reason.",
)
def update_loyalty(
    customer_id: int = Path(..., gt=0, description="Customer ID"),
    data: LoyaltyUpdateRequest = ...,
    user: User = Depends(require_permission("customers:update")),
    db: Session = Depends(get_db),
):
    record = CustomerService(db).update_loyalty_points(
        user.tenant_id,
        customer_id,
        new_points=data.points,
        reason=data.reason,
        user=user,
    )
    return LoyaltyResponse.model_validate(record)


@router.delete(
    "/{customer_id}/loyalty",
    response_model=LoyaltyDeleteResponse,
    summary="Delete or reset customer loyalty points",
    description="Resets the customer's loyalty points balance to zero.",
)
def delete_loyalty(
    customer_id: int = Path(..., gt=0, description="Customer ID"),
    user: User = Depends(require_permission("customers:delete")),
    db: Session = Depends(get_db),
):
    res = CustomerService(db).delete_loyalty_points(
        user.tenant_id,
        customer_id,
        user=user,
    )
    return LoyaltyDeleteResponse(
        success=True,
        message="Customer loyalty balance reset successfully",
        data=res,
    )


@router.patch(
    "/{customer_id}/status",
    response_model=CustomerResponse,
)
def update_customer_status(
    customer_id: int = Path(..., gt=0),
    data: CustomerStatusUpdate = ...,
    user: User = Depends(require_permission("customers:update")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).update_customer_status(
        user.tenant_id,
        customer_id,
        data.status,
        user=user,
    )


@router.patch(
    "/{customer_id}/credit-limit",
    response_model=CustomerResponse,
)
def update_credit_limit(
    customer_id: int = Path(..., gt=0),
    data: CreditLimitUpdateRequest = ...,
    user: User = Depends(require_permission("customers:update")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).update_credit_limit(
        user.tenant_id,
        customer_id,
        data.credit_limit,
        user=user,
    )


@router.get(
    "/{customer_id}/ledger",
    response_model=CustomerLedgerStatementResponse,
)
def get_customer_ledger(
    customer_id: int = Path(..., gt=0),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_customer_ledger(
        user.tenant_id,
        customer_id,
        from_date=from_date,
        to_date=to_date,
        user=user,
        store_id=store_id,
    )


@router.post(
    "/{customer_id}/ledger/payment",
    response_model=CustomerLedgerEntryResponse,
    status_code=201,
)
def record_customer_payment(
    customer_id: int = Path(..., gt=0),
    data: CustomerPaymentRequest = ...,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).record_customer_payment(
        user.tenant_id,
        customer_id,
        data,
        user=user,
    )


@router.get(
    "/{customer_id}/ledger/pdf",
    summary="Download or Preview Customer Ledger PDF",
    description="Exports or previews customer account statement/ledger. Mode can be 'download' (attachment .pdf) or 'preview' (visual PNG preview in Swagger UI / browser).",
    responses={
        200: {
            "content": {
                "application/pdf": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}, "description": "Visual document PNG preview for Swagger UI / browser"},
            },
            "description": "Rendered Ledger PDF download or visual PNG preview for Swagger UI.",
        }
    },
)
def export_customer_ledger_pdf(
    customer_id: int = Path(..., gt=0),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    mode: Literal["download", "preview"] = Query(default="download", description="Delivery mode: 'download' or 'preview'"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    pdf_stream = CustomerService(db).export_ledger_pdf(
        user.tenant_id,
        customer_id,
        from_date=from_date,
        to_date=to_date,
        user=user,
        store_id=store_id,
    )
    return render_pdf_or_preview(
        pdf_content=pdf_stream,
        filename_base=f"customer_{customer_id}_ledger",
        mode=mode,
    )


@router.post(
    "/{customer_id}/send-ledger-pdf",
    response_model=SendLedgerPdfResponse,
)
def send_customer_ledger_pdf(
    customer_id: int = Path(..., gt=0),
    channel: str = Query("WHATSAPP", pattern="^(WHATSAPP|SMS|EMAIL)$"),
    store_id: Optional[int] = Query(None, gt=0, description="Optional store scope ID"),
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).send_ledger_pdf(
        user.tenant_id,
        customer_id,
        channel=channel,
        user=user,
        store_id=store_id,
    )


@router.get(
    "/{customer_id}/public-ledger-pdf",
    include_in_schema=False,
)
def public_customer_ledger_pdf(
    customer_id: int = Path(..., gt=0),
    token: str = Query(..., min_length=20),
    db: Session = Depends(get_db),
):
    customer = db.query(Customer).filter(Customer.id == customer_id).first()
    if not customer:
        raise NotFoundException("Customer not found")
    if not verify_public_document_token(token, "customer-ledger", customer.id, customer.tenant_id):
        raise HTTPException(status_code=403, detail="Invalid or expired ledger link")

    pdf_stream = CustomerService(db).export_ledger_pdf(
        customer.tenant_id,
        customer.id,
        store_id=getattr(customer, "store_id", None),
    )
    return StreamingResponse(
        pdf_stream,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename=customer_{customer.id}_ledger.pdf",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post(
    "/notifications/sms",
    response_model=CommunicationResponse,
    include_in_schema=False,
)
def send_sms(
    data: CommunicationCreate,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    if data.communication_type != "SMS":
        raise HTTPException(
            status_code=422,
            detail="Only SMS communication type is allowed for this endpoint",
        )

    return CustomerService(db).send_communication(
        user.tenant_id,
        data,
        user=user,
    )


@router.get(
    "/notifications/sms",
    response_model=CustomerCommunicationListResponse,
    include_in_schema=False,
)
def get_sms_notifications(
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    store_id: Optional[int] = Query(None, gt=0, description="Filter SMS notifications by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    sms_list = CustomerService(db).get_communications_by_type(
        user.tenant_id,
        "SMS",
        page=page,
        page_size=page_size,
        store_id=store_id,
        user=user,
    )
    return {
        "success": True,
        "message": "SMS notifications retrieved successfully" if sms_list else "No SMS notifications found",
        "data": sms_list,
    }


@router.post(
    "/notifications/whatsapp",
    response_model=CommunicationResponse,
    include_in_schema=False,
)
def send_whatsapp(
    data: CommunicationCreate,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    if data.communication_type != "WHATSAPP":
        raise HTTPException(
            status_code=422,
            detail="Only WHATSAPP communication type is allowed for this endpoint",
        )

    return CustomerService(db).send_communication(
        user.tenant_id,
        data,
        user=user,
    )


@router.get(
    "/notifications/whatsapp",
    response_model=CustomerCommunicationListResponse,
    include_in_schema=False,
)
def get_whatsapp_notifications(
    page: Optional[int] = Query(None, ge=1),
    page_size: Optional[int] = Query(None, ge=1, le=100),
    store_id: Optional[int] = Query(None, gt=0, description="Filter WhatsApp notifications by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    wa_list = CustomerService(db).get_communications_by_type(
        user.tenant_id,
        "WHATSAPP",
        page=page,
        page_size=page_size,
        store_id=store_id,
        user=user,
    )
    return {
        "success": True,
        "message": "WhatsApp notifications retrieved successfully" if wa_list else "No WhatsApp notifications found",
        "data": wa_list,
    }


@router.post(
    "/campaigns/send",
    response_model=CampaignSendResponse,
)
def send_campaign(
    data: CampaignSendRequest,
    user: User = Depends(require_permission("customers:create")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).send_campaign(
        user.tenant_id,
        data,
        user=user,
    )


@router.get(
    "/customer-analytics/top-customers",
    response_model=list[TopCustomerResponse],
)
def top_customers(
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    limit: Optional[int] = Query(10, ge=1, le=100),
    store_id: Optional[int] = Query(None, gt=0, description="Filter top customers by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_top_customers(
        user.tenant_id,
        from_date=from_date,
        to_date=to_date,
        limit=limit or 10,
        store_id=store_id,
        user=user,
    )


@router.get(
    "/customer-analytics/retention",
    response_model=RetentionResponse,
)
def retention_report(
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    store_id: Optional[int] = Query(None, gt=0, description="Filter retention report by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_retention_report(
        user.tenant_id,
        from_date=from_date,
        to_date=to_date,
        store_id=store_id,
        user=user,
    )


@router.get(
    "/customer-analytics/lifetime-value",
    response_model=list[LifetimeValueResponse],
)
def lifetime_value(
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    store_id: Optional[int] = Query(None, gt=0, description="Filter LTV report by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_lifetime_value(
        user.tenant_id,
        from_date=from_date,
        to_date=to_date,
        store_id=store_id,
        user=user,
    )


@router.get(
    "/customer-analytics/loyalty-report",
    response_model=list[LoyaltyReportResponse],
)
def loyalty_report(
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    store_id: Optional[int] = Query(None, gt=0, description="Filter loyalty report by store ID"),
    user: User = Depends(require_permission("customers:read")),
    db: Session = Depends(get_db),
):
    return CustomerService(db).get_loyalty_report(
        user.tenant_id,
        from_date=from_date,
        to_date=to_date,
        store_id=store_id,
        user=user,
    )
