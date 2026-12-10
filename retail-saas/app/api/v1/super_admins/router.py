from typing import Optional
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import UnauthorizedException
from app.core.security import (
    blacklist_token,
    create_super_admin_access_token,
    create_super_admin_refresh_token,
    decode_token,
    get_current_super_admin,
    is_token_blacklisted,
    super_admin_security_scheme,
)
from app.models.super_admin import SuperAdmin
from app.schemas.super_admin import (
    BroadcastAnnouncementRequest,
    BroadcastAnnouncementResponse,
    SuperAdminAuditLogItem,
    SuperAdminAuditLogListResponse,
    SuperAdminChangePassword,
    SuperAdminCreate,
    SuperAdminDashboardResponse,
    SuperAdminExtendTrialRequest,
    SuperAdminInvoiceDetailResponse,
    SuperAdminInvoiceListResponse,
    SuperAdminListResponse,
    SuperAdminLogin,
    SuperAdminLogoutRequest,
    SuperAdminMessageResponse,
    SuperAdminOTPSend,
    SuperAdminOTPSendResponse,
    SuperAdminOTPVerify,
    SuperAdminOverridePlanRequest,
    SuperAdminPINLogin,
    SuperAdminPINReset,
    SuperAdminPINSetup,
    SuperAdminPINSetupResponse,
    SuperAdminProfileResponse,
    SuperAdminProfileUpdate,
    SuperAdminRefreshToken,
    SuperAdminResponse,
    SuperAdminStatusUpdate,
    SuperAdminStoreListResponse,
    SuperAdminStoreOwnerCreate,
    SuperAdminStoreOwnerUpdate,
    SuperAdminSubscriptionListResponse,
    SuperAdminTenantDeleteResponse,
    SuperAdminTenantDetailResponse,
    SuperAdminTenantListResponse,
    SuperAdminTenantResponse,
    SuperAdminTenantSubscriptionDetailResponse,
    SuperAdminTenantUserListResponse,
    SuperAdminTenantUserResponse,
    SuperAdminTokenResponse,
    SuperAdminTransferPrimaryResponse,
    SuperAdminUpdate,
    SystemHealthResponse,
    TenantImpersonationResponse,
    TenantStatusUpdate,
)
from app.schemas.saas_plan import (
    SaaSPlanCreate,
    SaaSPlanListResponse,
    SaaSPlanResponse,
    SaaSPlanUpdate,
)
from app.schemas.saas_entitlement import (
    PlanLimitsConfigureRequest,
    PlanLimitsConfigureResponse,
    SaaSPlanEntitlementCreate,
    SaaSPlanEntitlementListResponse,
    SaaSPlanEntitlementResponse,
    SaaSPlanEntitlementUpdate,
)
from app.schemas.saas_subscription import SaaSSubscriptionLifecycleRunResponse
from app.schemas.saas_upi import (
    UPIAdminTransactionResponse,
    UPITransactionListResponse,
    UPIRejectRequest,
)
from app.core.redis_lock import RedisDistributedLock, SAAS_LIFECYCLE_LOCK_KEY
from app.services.saas_subscription_lifecycle_service import SaaSSubscriptionLifecycleService
from app.services.saas_upi_service import SaaSUPIService
from app.services.super_admin_service import SuperAdminService


router = APIRouter(
    prefix="/super-admins",
    tags=["Super Admins"],
)


@router.post(
    "/login",
    response_model=SuperAdminTokenResponse,
    summary="Super Admin Login",
)
def super_admin_login(
    data: SuperAdminLogin,
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).login(data)


@router.post(
    "/refresh",
    response_model=SuperAdminTokenResponse,
    summary="Refresh Super Admin Token",
)
def refresh_super_admin_token(
    data: SuperAdminRefreshToken,
    db: Session = Depends(get_db),
):
    refresh_token = data.refresh_token
    if is_token_blacklisted(refresh_token):
        raise UnauthorizedException(
            "Super Admin refresh token has been revoked"
        )
    payload = decode_token(refresh_token)

    if payload.get("type") != "super_admin_refresh":
        raise UnauthorizedException(
            "Invalid Super Admin refresh token"
        )

    if payload.get("role") != "SUPERADMIN":
        raise UnauthorizedException(
            "Invalid Super Admin refresh token"
        )

    super_admin_id = payload.get("sub")

    if not super_admin_id:
        raise UnauthorizedException(
            "Invalid Super Admin refresh token"
        )

    try:
        super_admin_id = int(super_admin_id)
    except (TypeError, ValueError) as exc:
        raise UnauthorizedException(
            "Invalid Super Admin ID"
        ) from exc

    service = SuperAdminService(db)

    super_admin = service.get_by_id(
        super_admin_id
    )

    if not super_admin.is_active:
        raise UnauthorizedException(
            "Super Admin account is disabled"
        )

    token_data = {
        "sub": str(super_admin.id),
        "role": "SUPERADMIN",
    }

    return {
        "access_token": create_super_admin_access_token(
            token_data
        ),
        "refresh_token": create_super_admin_refresh_token(
            token_data
        ),
        "token_type": "bearer",
    }


@router.post(
    "/logout",
    response_model=SuperAdminMessageResponse,
    summary="Super Admin Logout",
    description="Revokes the active Super Admin access token (and optional refresh token).",
)
def super_admin_logout(
    data: Optional[SuperAdminLogoutRequest] = Body(default=None),
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(
        super_admin_security_scheme
    ),
):
    if credentials and credentials.credentials:
        blacklist_token(credentials.credentials)
    if data and data.refresh_token:
        blacklist_token(data.refresh_token)
    return {
        "success": True,
        "message": "Super Admin logged out successfully",
    }


@router.post(
    "/login/pin",
    response_model=SuperAdminTokenResponse,
    summary="Super Admin PIN Login",
    description="Quick login using registered email or phone with 4-6 digit security PIN.",
)
def super_admin_login_with_pin(
    data: SuperAdminPINLogin,
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).login_with_pin(data)


@router.post(
    "/otp/send",
    response_model=SuperAdminOTPSendResponse,
    summary="Send Login OTP",
    description="Generate and send a 6-digit OTP to Super Admin registered email or phone.",
)
def super_admin_send_otp(
    data: SuperAdminOTPSend,
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).send_otp(data)


@router.post(
    "/otp/verify",
    response_model=SuperAdminTokenResponse,
    summary="Verify OTP & Login",
    description="Verify the 6-digit OTP and receive JWT access & refresh tokens.",
)
def super_admin_verify_otp(
    data: SuperAdminOTPVerify,
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).verify_otp_and_login(data)


@router.post(
    "/pin/setup",
    response_model=SuperAdminPINSetupResponse,
    summary="Setup / Change Security PIN",
    description="Set or change a 4 or 6 digit security PIN using email or mobile number.",
)
def super_admin_setup_pin(
    data: SuperAdminPINSetup,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(
        super_admin_security_scheme
    ),
    db: Session = Depends(get_db),
):
    current_super_admin = None
    if credentials and credentials.credentials:
        try:
            current_super_admin = get_current_super_admin(
                credentials=credentials, db=db
            )
        except Exception:
            current_super_admin = None

    return SuperAdminService(db).setup_pin(
        super_admin_id=current_super_admin.id if current_super_admin else None,
        data=data,
        current_super_admin=current_super_admin,
    )


@router.post(
    "/pin/reset",
    response_model=SuperAdminPINSetupResponse,
    summary="Reset Security PIN with OTP",
    description="Reset a 4 or 6 digit security PIN using verified OTP.",
)
def super_admin_reset_pin(
    data: SuperAdminPINReset,
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).reset_pin(data)


@router.get(
    "/profile",
    response_model=SuperAdminProfileResponse,
    summary="Get Current Super Admin Profile",
)
@router.get(
    "/me",
    response_model=SuperAdminResponse,
    summary="Get Current Super Admin Profile (Alias)",
    include_in_schema=False,
)
def get_current_super_admin_profile(
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
):
    return current_super_admin


@router.patch(
    "/profile",
    response_model=SuperAdminProfileResponse,
    summary="Unified Super Admin Profile Update",
    description="Single consolidated API to update all Super Admin profile information: full_name, phone, email, password, and security PIN.",
)
@router.patch(
    "/me",
    response_model=SuperAdminResponse,
    summary="Update Current Super Admin Profile (Alias)",
    include_in_schema=False,
)
def update_current_super_admin_profile(
    data: SuperAdminProfileUpdate,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    """
    Consolidated single API: updates Super Admin full_name, phone, email, password, and security PIN in one place.
    """
    return SuperAdminService(db).update_profile(
        current_super_admin.id,
        data,
    )


@router.get(
    "/dashboard",
    response_model=SuperAdminDashboardResponse,
    summary="Super Admin Dashboard",
)
def super_admin_dashboard(
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).dashboard()


@router.post(
    "/tenants",
    response_model=SuperAdminTenantDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Store Owner (Tenant)",
    description="Creates a new Store Owner (Tenant) account with initial store, admin credentials, and SaaS subscription.",
)
@router.post(
    "/store-owners",
    response_model=SuperAdminTenantDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Store Owner",
    description="Alias endpoint for creating a Store Owner (Tenant).",
    include_in_schema=False,
)
def create_tenant(
    data: SuperAdminStoreOwnerCreate,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).create_tenant(data)


@router.get(
    "/tenants",
    response_model=SuperAdminTenantListResponse,
    summary="List Store Owners (Tenants)",
)
@router.get(
    "/store-owners",
    response_model=SuperAdminTenantListResponse,
    summary="List Store Owners",
    include_in_schema=False,
)
def list_tenants(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    search: str | None = Query(None, description="Search by name, domain, or admin email"),
    is_active: bool | None = Query(None, description="Filter by active status"),
    plan: str | None = Query(None, description="Filter by plan name"),
    subscription_status: str | None = Query(None, description="Filter by subscription status"),
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).list_tenants(
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
        plan=plan,
        subscription_status=subscription_status,
    )


@router.get(
    "/tenants/{tenant_id}",
    response_model=SuperAdminTenantDetailResponse,
    summary="Get Store Owner (Tenant)",
)
@router.get(
    "/store-owners/{tenant_id}",
    response_model=SuperAdminTenantDetailResponse,
    summary="Get Store Owner",
    include_in_schema=False,
)
def get_tenant(
    tenant_id: int,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).get_tenant(
        tenant_id
    )


@router.patch(
    "/tenants/{tenant_id}",
    response_model=SuperAdminTenantDetailResponse,
    summary="Update Store Owner (Tenant)",
    description="Updates Store Owner (Tenant) information such as store name, address, owner contact, and status.",
)
@router.patch(
    "/store-owners/{tenant_id}",
    response_model=SuperAdminTenantDetailResponse,
    summary="Update Store Owner",
    description="Alias endpoint for updating a Store Owner (Tenant).",
    include_in_schema=False,
)
def update_tenant(
    tenant_id: int,
    data: SuperAdminStoreOwnerUpdate,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).update_tenant(
        tenant_id,
        data,
    )


@router.delete(
    "/tenants/{tenant_id}",
    response_model=SuperAdminTenantDeleteResponse,
    summary="Delete Store Owner (Tenant)",
    description="Deactivates a Store Owner (Tenant) account and disables all associated stores and user logins.",
)
@router.delete(
    "/store-owners/{tenant_id}",
    response_model=SuperAdminTenantDeleteResponse,
    summary="Delete Store Owner",
    description="Alias endpoint for deleting a Store Owner (Tenant).",
    include_in_schema=False,
)
def delete_tenant(
    tenant_id: int,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).delete_tenant(
        tenant_id
    )


@router.patch(
    "/tenants/{tenant_id}/status",
    response_model=SuperAdminTenantResponse,
    summary="Activate or Deactivate Store Owner (Tenant)",
)
@router.patch(
    "/store-owners/{tenant_id}/status",
    response_model=SuperAdminTenantResponse,
    summary="Activate or Deactivate Store Owner",
    include_in_schema=False,
)
def update_tenant_status(
    tenant_id: int,
    data: TenantStatusUpdate,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).update_tenant_status(
        tenant_id,
        data.is_active,
    )


@router.get(
    "/tenants/{tenant_id}/users",
    response_model=SuperAdminTenantUserListResponse,
    summary="List Store Owner Users",
)
@router.get(
    "/store-owners/{tenant_id}/users",
    response_model=SuperAdminTenantUserListResponse,
    summary="List Store Owner Users",
    include_in_schema=False,
)
def list_tenant_users(
    tenant_id: int,
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    search: str | None = Query(None, description="Search by full name, email, or phone"),
    role: str | None = Query(None, description="Filter by role name (e.g. admin, manager, staff)"),
    is_active: bool | None = Query(None, description="Filter by active status"),
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).list_tenant_users(
        tenant_id=tenant_id,
        page=page,
        page_size=page_size,
        search=search,
        role=role,
        is_active=is_active,
    )


@router.get(
    "/tenants/{tenant_id}/stores",
    response_model=SuperAdminStoreListResponse,
    summary="List Store Owner Stores",
)
@router.get(
    "/store-owners/{tenant_id}/stores",
    response_model=SuperAdminStoreListResponse,
    summary="List Store Owner Stores",
    include_in_schema=False,
)
def list_tenant_stores(
    tenant_id: int,
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    search: str | None = Query(None, description="Search by name, code, city, phone, or email"),
    is_active: bool | None = Query(None, description="Filter by active status"),
    is_main: bool | None = Query(None, description="Filter by main store flag"),
    city: str | None = Query(None, description="Filter by city"),
    state: str | None = Query(None, description="Filter by state"),
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).list_tenant_stores(
        tenant_id=tenant_id,
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
        is_main=is_main,
        city=city,
        state=state,
    )


@router.get(
    "/tenants/{tenant_id}/subscription",
    response_model=SuperAdminTenantSubscriptionDetailResponse,
    summary="Get Store Owner Subscription Detail",
)
@router.get(
    "/store-owners/{tenant_id}/subscription",
    response_model=SuperAdminTenantSubscriptionDetailResponse,
    summary="Get Store Owner Subscription Detail",
    include_in_schema=False,
)
def get_tenant_subscription(
    tenant_id: int,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Retrieves deep subscription and entitlement detail for a specific Store Owner (tenant):
    - Authoritative current subscription and SaaS plan
    - Pending upgrade plan (if any)
    - Scheduled downgrade plan (if any)
    - Real-time resource usage vs limit summary (stores, users, products)
    - Recent SaaS invoices (latest 5)
    - Latest unpaid invoice
    Super Admin authorization required.
    """
    return SuperAdminService(db).get_tenant_subscription(tenant_id)


@router.post(
    "/tenants/{tenant_id}/impersonate",
    response_model=TenantImpersonationResponse,
    summary="Impersonate Tenant / Store Owner (Support Mode)",
    description="Generates a scoped JWT access token for the tenant's primary admin, allowing Super Admin support staff to diagnose issues directly without knowing the owner's password.",
)
@router.post(
    "/store-owners/{tenant_id}/impersonate",
    response_model=TenantImpersonationResponse,
    summary="Impersonate Store Owner (Alias)",
    include_in_schema=False,
)
def impersonate_tenant(
    tenant_id: int,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).impersonate_tenant(
        tenant_id=tenant_id,
        current_super_admin=current_super_admin,
    )


@router.post(
    "/tenants/{tenant_id}/impersonate/end",
    response_model=SuperAdminMessageResponse,
    summary="End Tenant Impersonation Session",
    description="End and record completion of a tenant impersonation session.",
)
@router.post(
    "/store-owners/{tenant_id}/impersonate/end",
    response_model=SuperAdminMessageResponse,
    summary="End Tenant Impersonation Session (Alias)",
    include_in_schema=False,
)
def end_tenant_impersonation(
    tenant_id: int,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).end_impersonation(
        tenant_id=tenant_id,
        current_super_admin=current_super_admin,
    )


@router.post(
    "/tenants/{tenant_id}/subscription/extend-trial",
    response_model=SuperAdminTenantSubscriptionDetailResponse,
    summary="Extend Tenant SaaS Trial",
    description="Manually extends the trial period of a Tenant by a given number of days.",
)
def extend_tenant_trial(
    tenant_id: int,
    data: SuperAdminExtendTrialRequest,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).extend_trial(
        tenant_id=tenant_id,
        data=data,
        current_super_admin=current_super_admin,
    )


@router.post(
    "/tenants/{tenant_id}/subscription/override-plan",
    response_model=SuperAdminTenantSubscriptionDetailResponse,
    summary="Directly Override / Activate SaaS Plan",
    description="Directly activates or changes a Tenant's SaaS subscription (e.g. for offline payments, enterprise deals) and records a paid invoice.",
)
def override_tenant_plan(
    tenant_id: int,
    data: SuperAdminOverridePlanRequest,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).override_plan(
        tenant_id=tenant_id,
        data=data,
        current_super_admin=current_super_admin,
    )


# =========================
# SAAS PLAN MANAGEMENT APIS
# =========================


@router.post(
    "/saas-plans",
    response_model=SaaSPlanResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create SaaS Plan",
)
def create_saas_plan(
    data: SaaSPlanCreate,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).create_plan(data)


@router.get(
    "/saas-plans",
    response_model=SaaSPlanListResponse,
    summary="List SaaS Plans",
)
def list_saas_plans(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    search: str | None = Query(None, description="Search by plan name or code"),
    is_active: bool | None = Query(None, description="Filter by active status"),
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).list_plans(
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
    )


@router.get(
    "/saas-plans/{plan_id}",
    response_model=SaaSPlanResponse,
    summary="Get SaaS Plan Details",
)
def get_saas_plan(
    plan_id: int,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).get_plan(plan_id)


@router.patch(
    "/saas-plans/{plan_id}",
    response_model=SaaSPlanResponse,
    summary="Update SaaS Plan",
)
def update_saas_plan(
    plan_id: int,
    data: SaaSPlanUpdate,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).update_plan(
        plan_id,
        data,
    )


@router.patch(
    "/saas-plans/{plan_id}/activate",
    response_model=SaaSPlanResponse,
    summary="Activate SaaS Plan",
)
def activate_saas_plan(
    plan_id: int,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).activate_plan(plan_id)


@router.patch(
    "/saas-plans/{plan_id}/deactivate",
    response_model=SaaSPlanResponse,
    summary="Deactivate SaaS Plan",
)
def deactivate_saas_plan(
    plan_id: int,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).deactivate_plan(plan_id)


# ===============================
# SAAS PLAN ENTITLEMENT APIS
# ===============================


@router.get(
    "/saas-plans/{plan_id}/entitlements",
    response_model=SaaSPlanEntitlementListResponse,
    summary="List SaaS Plan Entitlements",
)
def list_plan_entitlements(
    plan_id: int,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).list_plan_entitlements(plan_id)


@router.post(
    "/saas-plans/{plan_id}/entitlements",
    response_model=SaaSPlanEntitlementResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create SaaS Plan Entitlement",
)
def create_plan_entitlement(
    plan_id: int,
    data: SaaSPlanEntitlementCreate,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).create_plan_entitlement(plan_id, data)


@router.put(
    "/saas-plans/{plan_id}/entitlements/{dimension}",
    response_model=SaaSPlanEntitlementResponse,
    summary="Update SaaS Plan Entitlement",
)
def update_plan_entitlement(
    plan_id: int,
    dimension: str,
    data: SaaSPlanEntitlementUpdate,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).update_plan_entitlement(plan_id, dimension, data)


@router.delete(
    "/saas-plans/{plan_id}/entitlements/{dimension}",
    response_model=SuperAdminMessageResponse,
    status_code=status.HTTP_200_OK,
    summary="Delete SaaS Plan Entitlement",
)
def delete_plan_entitlement(
    plan_id: int,
    dimension: str,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    SuperAdminService(db).delete_plan_entitlement(plan_id, dimension)
    return {"success": True, "message": f"Entitlement '{dimension}' deleted for plan {plan_id}"}


@router.put(
    "/saas-plans/{plan_id}/configure-limits",
    response_model=PlanLimitsConfigureResponse,
    summary="Configure All Plan Limits/Entitlements in a Single API",
)
def configure_plan_limits_by_path(
    plan_id: str,
    data: PlanLimitsConfigureRequest,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Authoritative single API to configure all limits (users, stores, products, monthly_orders, etc.) for a plan in one request.
    Can set numbers or unlimited (is_unlimited=True / null).
    plan_id can be an ID (e.g. 1, 2, 3) or code (e.g. 'basic', 'pro', 'enterprise').
    """
    return SuperAdminService(db).configure_plan_limits(plan_id, data)


@router.get(
    "/upi-transactions",
    response_model=UPITransactionListResponse,
    summary="List SaaS UPI Transactions (Super Admin)",
)
def list_upi_transactions(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    status: str | None = Query(None, description="Filter by status (pending, submitted, verified, rejected)"),
    reference: str | None = Query(None, description="Filter by reference"),
    utr: str | None = Query(None, description="Filter by UTR"),
    tenant_id: int | None = Query(None, description="Filter by tenant ID"),
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Paginated list of all SaaS UPI transactions across tenants.
    Super Admin authorization required.
    """
    return SaaSUPIService(db).list_transactions_admin(
        page=page,
        page_size=page_size,
        status=status,
        reference=reference,
        utr=utr,
        tenant_id=tenant_id,
    )


@router.get(
    "/upi-transactions/{reference}",
    response_model=UPIAdminTransactionResponse,
    summary="Get SaaS UPI Transaction Detail (Super Admin)",
)
def get_upi_transaction(
    reference: str,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Retrieves detail of any SaaS UPI transaction by reference.
    Super Admin authorization required.
    """
    return SaaSUPIService(db).get_transaction_admin(reference=reference)


@router.post(
    "/upi-transactions/{reference}/verify",
    response_model=UPIAdminTransactionResponse,
    summary="Verify SaaS UPI Transaction (Super Admin)",
)
def verify_upi_transaction(
    reference: str,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Atomically verifies a submitted UPI transaction:
    - Transitions transaction submitted -> verified
    - Transitions invoice unpaid -> paid
    - Transitions subscription trialing/past_due -> active
    - Synchronizes tenant projection
    Super Admin authorization required.
    """
    return SaaSUPIService(db).verify_transaction(
        reference=reference,
        super_admin_id=current_super_admin.id,
    )


@router.post(
    "/upi-transactions/{reference}/reject",
    response_model=UPIAdminTransactionResponse,
    summary="Reject SaaS UPI Transaction (Super Admin)",
)
def reject_upi_transaction(
    reference: str,
    data: UPIRejectRequest,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Atomically rejects a submitted UPI transaction:
    - Transitions transaction submitted -> rejected with reason
    - Invoice remains unpaid; subscription unchanged
    - Record preserved for audit/history
    Super Admin authorization required.
    """
    return SaaSUPIService(db).reject_transaction(
        reference=reference,
        super_admin_id=current_super_admin.id,
        rejection_reason=data.rejection_reason,
    )


# ==========================================
# P2 TASK 10: SAAS SUBSCRIPTION & BILLING OVERSIGHT
# ==========================================


@router.get(
    "/subscriptions",
    response_model=SuperAdminSubscriptionListResponse,
    summary="List SaaS Subscriptions (Super Admin)",
)
def list_subscriptions(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    status: str | None = Query(None, description="Filter by status (trialing, active, past_due, cancelled, expired)"),
    plan_id: int | None = Query(None, ge=1, description="Filter by SaaS plan ID"),
    tenant_id: int | None = Query(None, ge=1, description="Filter by tenant ID"),
    has_pending_plan: bool | None = Query(None, description="Filter subscriptions with pending upgrade"),
    has_scheduled_plan: bool | None = Query(None, description="Filter subscriptions with scheduled downgrade"),
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Platform-wide paginated SaaS subscription oversight.
    Super Admin authorization required.
    """
    return SuperAdminService(db).list_subscriptions(
        page=page,
        page_size=page_size,
        status=status,
        plan_id=plan_id,
        tenant_id=tenant_id,
        has_pending_plan=has_pending_plan,
        has_scheduled_plan=has_scheduled_plan,
    )


@router.get(
    "/invoices",
    response_model=SuperAdminInvoiceListResponse,
    summary="List SaaS Invoices (Super Admin)",
)
def list_invoices(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    status: str | None = Query(None, description="Filter by invoice status (unpaid, paid, cancelled)"),
    billing_reason: str | None = Query(None, description="Filter by billing reason (trial_conversion, subscription_cycle, plan_upgrade, manual_renewal, offline_payment, promotional, enterprise_deal)"),
    tenant_id: int | None = Query(None, ge=1, description="Filter by tenant ID"),
    search: str | None = Query(None, description="Search by invoice number"),
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Platform-wide paginated SaaS invoice oversight.
    Super Admin authorization required.
    """
    return SuperAdminService(db).list_invoices(
        page=page,
        page_size=page_size,
        status=status,
        billing_reason=billing_reason,
        tenant_id=tenant_id,
        search=search,
    )


@router.get(
    "/invoices/{invoice_id}",
    response_model=SuperAdminInvoiceDetailResponse,
    summary="Get SaaS Invoice Detail (Super Admin)",
)
def get_invoice(
    invoice_id: int,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Retrieves deep detail for a specific SaaS invoice:
    - Authoritative invoice fields
    - Associated tenant and subscription
    - SaaS plan details
    - Complete history of associated UPI payment attempts
    Super Admin authorization required.
    """
    return SuperAdminService(db).get_invoice(invoice_id)


# ==========================================
# ENTERPRISE PLATFORM OPERATIONS: AUDIT, HEALTH, BROADCAST
# ==========================================

@router.get(
    "/audit-logs",
    response_model=SuperAdminAuditLogListResponse,
    summary="List Platform Audit Logs (Super Admin)",
    description="Query platform-wide activity and security audit logs, filterable by tenant, action, entity type, and search keyword.",
)
def list_audit_logs(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    action: Optional[str] = Query(None, description="Filter by action name (e.g. TENANT_IMPERSONATED, UPI_VERIFIED)"),
    tenant_id: Optional[int] = Query(None, description="Filter by tenant ID"),
    entity_type: Optional[str] = Query(None, description="Filter by entity type (e.g. tenant, saas_subscription, invoice)"),
    search: Optional[str] = Query(None, description="Search term for action, entity_type, or entity_id"),
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).list_audit_logs(
        page=page,
        page_size=page_size,
        action=action,
        tenant_id=tenant_id,
        entity_type=entity_type,
        search=search,
    )


@router.get(
    "/system-health",
    response_model=SystemHealthResponse,
    summary="Platform Infrastructure & System Health",
    description="Real-time operational health check for database and Redis cache with response latencies.",
)
def get_system_health(
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).get_system_health()


@router.post(
    "/broadcast-announcement",
    response_model=BroadcastAnnouncementResponse,
    summary="Publish System Broadcast Announcement",
    description="Publishes a maintenance window or critical alert banner to all active POS terminals.",
)
def set_broadcast_announcement(
    data: BroadcastAnnouncementRequest,
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).set_broadcast_announcement(
        data=data,
        current_super_admin=current_super_admin,
    )


@router.get(
    "/broadcast-announcement",
    response_model=BroadcastAnnouncementResponse,
    summary="Get Active Broadcast Announcement",
    description="Retrieves the current active broadcast announcement banner.",
)
def get_broadcast_announcement(
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).get_broadcast_announcement()


@router.delete(
    "/broadcast-announcement",
    response_model=SuperAdminMessageResponse,
    summary="Clear Broadcast Announcement",
    description="Clears the current active broadcast announcement banner.",
)
def delete_broadcast_announcement(
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).delete_broadcast_announcement()


@router.post(
    "/change-password",
    response_model=SuperAdminMessageResponse,
    summary="Change Super Admin Password",
    include_in_schema=False,
)
def change_password(
    data: SuperAdminChangePassword,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(
        super_admin_security_scheme
    ),
    db: Session = Depends(get_db),
):
    result = SuperAdminService(db).change_password(
        current_super_admin.id,
        data,
    )
    if credentials and credentials.credentials:
        blacklist_token(credentials.credentials)
    return result


@router.post(
    "/subscription-lifecycle/process",
    response_model=SaaSSubscriptionLifecycleRunResponse,
    summary="Process SaaS Subscription Lifecycle",
)
def process_subscription_lifecycle(
    current_super_admin: SuperAdmin = Depends(get_current_super_admin),
    db: Session = Depends(get_db),
):
    """
    Executes a complete SaaS subscription lifecycle run across all tenants.
    Super Admin access only.
    Protected by Redis distributed lock against concurrent automated or manual runs.
    """
    lock = RedisDistributedLock(SAAS_LIFECYCLE_LOCK_KEY, ttl_seconds=600)
    if not lock.acquire():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="SaaS subscription lifecycle execution is already in progress. Please retry shortly.",
        )
    try:
        svc = SaaSSubscriptionLifecycleService(db)
        result = svc.run_all()
        if not lock.is_valid() or not lock.renew():
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Distributed lock was lost during lifecycle execution: {lock.lock_lost_reason}",
            )
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        lock.release()


@router.post(
    "",
    response_model=SuperAdminResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Super Admin",
    description=(
        "Creates a secondary Super Admin account (Primary Super Admin only). "
        "Supports password and/or 4-6 digit security PIN."
    ),
)
def create_super_admin(
    data: SuperAdminCreate,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).create_super_admin(
        data,
        current_super_admin=current_super_admin,
    )


@router.get(
    "",
    response_model=SuperAdminListResponse,
    summary="List Super Admins",
    description="Lists all platform Super Admin accounts with search and status filters.",
)
def list_super_admins(
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page (1-100)"),
    search: str | None = Query(None, description="Search by full name, email, or phone"),
    is_active: bool | None = Query(None, description="Filter by active status"),
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).list_super_admins(
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
    )


@router.get(
    "/{super_admin_id}",
    response_model=SuperAdminResponse,
    summary="Get Super Admin",
)
def get_super_admin(
    super_admin_id: int,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).get_by_id(
        super_admin_id
    )


@router.patch(
    "/{super_admin_id}",
    response_model=SuperAdminResponse,
    summary="Update Super Admin",
    description="Updates Super Admin details, password, or PIN (Primary Super Admin for other accounts).",
)
def update_super_admin(
    super_admin_id: int,
    data: SuperAdminUpdate,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).update_super_admin(
        super_admin_id,
        data,
        current_super_admin=current_super_admin,
    )


@router.post(
    "/{super_admin_id}/transfer-primary",
    response_model=SuperAdminTransferPrimaryResponse,
    summary="Transfer Primary Super Admin Role",
    description=(
        "Atomically transfers the is_primary role from the current Primary Super Admin "
        "to another active Super Admin. Once transferred, the new Primary Super Admin can "
        "activate, deactivate, or delete the previous Primary Super Admin."
    ),
)
def transfer_primary_super_admin(
    super_admin_id: int,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).transfer_primary(
        super_admin_id,
        current_super_admin=current_super_admin,
    )


@router.patch(
    "/{super_admin_id}/status",
    response_model=SuperAdminResponse,
    summary="Activate or Deactivate Super Admin",
    description="Activates or deactivates a secondary Super Admin account (Primary Super Admin cannot be deactivated).",
)
def update_super_admin_status(
    super_admin_id: int,
    data: SuperAdminStatusUpdate,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).update_status(
        super_admin_id,
        data.is_active,
        current_super_admin=current_super_admin,
    )


@router.delete(
    "/{super_admin_id}",
    response_model=SuperAdminMessageResponse,
    summary="Delete Super Admin",
    description="Deletes a secondary Super Admin account (Primary Super Admin only; cannot delete self or primary).",
)
def delete_super_admin(
    super_admin_id: int,
    current_super_admin: SuperAdmin = Depends(
        get_current_super_admin
    ),
    db: Session = Depends(get_db),
):
    return SuperAdminService(db).delete_super_admin(
        super_admin_id,
        current_super_admin.id,
        current_super_admin=current_super_admin,
    )
