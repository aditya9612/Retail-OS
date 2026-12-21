
import uuid
from pathlib import Path as FilePath
from typing import Annotated, Any, Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import ForbiddenException
from app.core.security import (
    enforce_single_store_access,
    get_current_user,
    is_tenant_wide_authorized,
    require_permission,
    resolve_authorized_store_id,
    resolve_effective_store_id,
)
from app.models.user import User
from app.schemas.common import ActiveStatusUpdate, BasicStatusCounts, ListWithCountsResponse
from app.schemas.user import (
    MyProfileUpdate,
    RoleResponse,
    UserCreate,
    UserResponse,
    UserUpdate,
    AssignStoreRequest,
    AssignStoreResponse,
    RemoveStoreRequest,
    RemoveStoreResponse,
    UsersByStoreResponse,
)
from app.services.user_service import UserService
from app.utils.constants import RoleEnum, OFFICIAL_ROLES


router = APIRouter(
    prefix="/users",
    tags=["Users"],
)


USER_CREATE_OPENAPI_EXTRA = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "title": "UserCreateFormData",
                    "required": ["email", "full_name", "password", "phone"],
                    "properties": {
                        "email": {
                            "type": "string",
                            "format": "email",
                            "title": "Email Address",
                            "description": "Valid email address is required",
                        },
                        "full_name": {
                            "type": "string",
                            "title": "Full Name",
                            "description": "Full name of the user (2 to 100 characters)",
                        },
                        "password": {
                            "type": "string",
                            "format": "password",
                            "title": "Password",
                            "description": "Password (min 8 chars, 1 uppercase, 1 lowercase, 1 digit, 1 special char)",
                        },
                        "phone": {
                            "type": "string",
                            "title": "Phone Number",
                            "description": "Mandatory 10-digit Indian phone number",
                        },
                        "role": {
                            "type": "string",
                            "title": "Role Name",
                            "description": "Role name from GET /api/v1/roles (e.g. cashier, manager, admin, accountant, staff. Defaults to cashier if empty)",
                        },
                        "store_id": {
                            "type": "integer",
                            "title": "Store ID",
                            "description": "Store ID to assign the user to",
                        },
                        "pan_number": {
                            "type": "string",
                            "title": "PAN Number",
                            "description": "PAN card number (e.g. ABCDE1234F)",
                        },
                        "addhar_number": {
                            "type": "string",
                            "title": "Aadhaar Number",
                            "description": "Aadhaar card 12-digit number with valid Verhoeff checksum (e.g. 987654321012)",
                        },
                        "pancard": {
                            "type": "string",
                            "format": "binary",
                            "title": "PAN Card File",
                            "description": "PAN card document or image file (PDF/JPG/PNG, max 5MB)",
                        },
                        "addhar_card": {
                            "type": "string",
                            "format": "binary",
                            "title": "Aadhaar Card File",
                            "description": "Aadhaar card document or image file (PDF/JPG/PNG, max 5MB)",
                        },
                        "profile_photo": {
                            "type": "string",
                            "format": "binary",
                            "title": "Profile Photo File",
                            "description": "Profile photo image file (JPG/PNG/WEBP, max 2MB)",
                        },
                    },
                }
            },
        },
    }
}


async def _save_user_file(
    file: Any,
    prefix: str,
    max_size: int = 5 * 1024 * 1024,
    allowed_exts: Optional[set[str]] = None,
) -> Optional[str]:
    if not file:
        return None

    content = await file.read()
    if not content:
        return None

    filename = getattr(file, "filename", None)
    if not filename:
        text_val = content.decode("utf-8", errors="ignore").strip()
        return text_val if text_val else None

    if len(content) > max_size:
        max_mb = max_size // (1024 * 1024)
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"{prefix.replace('_', ' ').title()} file exceeds maximum allowed size of {max_mb}MB",
        )

    ext = FilePath(filename).suffix.lower()
    if not ext:
        content_type = getattr(file, "content_type", "")
        if "pdf" in content_type:
            ext = ".pdf"
        elif "png" in content_type:
            ext = ".png"
        elif "jpeg" in content_type or "jpg" in content_type:
            ext = ".jpg"
        elif "webp" in content_type:
            ext = ".webp"
        else:
            ext = ".bin"

    if allowed_exts and ext not in allowed_exts:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid file type '{ext}' for {prefix.replace('_', ' ')}. Allowed: {', '.join(sorted(allowed_exts))}",
        )

    unique_filename = f"{prefix}_{uuid.uuid4().hex[:12]}{ext}"
    user_upload_dir = FilePath("uploads") / "users"
    user_upload_dir.mkdir(parents=True, exist_ok=True)

    file_path = user_upload_dir / unique_filename
    with open(file_path, "wb") as f:
        f.write(content)

    return f"/uploads/users/{unique_filename}"


def _resolve_user_create_store_id(
    db: Session,
    current_user: User,
    requested_store_id: Optional[int],
) -> tuple[Optional[int], Optional[int]]:
    if not is_tenant_wide_authorized(current_user, db):
        if current_user.store_id is None:
            raise ForbiddenException("Access denied: user has no assigned store")

        if requested_store_id is not None and requested_store_id != current_user.store_id:
            raise ForbiddenException("Access denied: cannot create user for another store")

        return current_user.store_id, current_user.store_id

    effective_store_id = resolve_authorized_store_id(
        db,
        current_user,
        requested_store_id,
        allow_tenant_default=False,
        allow_unscoped_if_tenant_wide=True,
        require_active=False,
    )

    return effective_store_id, None


def _get_authorized_target_user(
    db: Session,
    current_user: User,
    user_id: int,
) -> tuple[User, Optional[int]]:
    target_user = UserService(db).get_user(
        current_user.tenant_id,
        user_id,
    )

    enforce_single_store_access(
        db,
        current_user,
        target_user.store_id,
        cross_store_msg="Access denied to user of another store",
        not_found_msg="User not found",
    )

    staff_scope = (
        None
        if is_tenant_wide_authorized(current_user, db)
        else current_user.store_id
    )

    return target_user, staff_scope


@router.post(
    "",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create User",
    description="Create a new user with role, mandatory phone number, and KYC/profile details. Supports multipart/form-data with file uploads.",
    openapi_extra=USER_CREATE_OPENAPI_EXTRA,
)
async def create_user(
    request: Request,
    current_user: User = Depends(require_permission("users:create")),
    db: Session = Depends(get_db),
):
    ct = request.headers.get("content-type", "")

    # JSON request handling
    if "application/json" in ct:
        try:
            body = await request.json()
        except Exception as e:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from e

        if not isinstance(body, dict):
            raise HTTPException(
                status_code=422,
                detail="Request body must be a JSON object",
            )

        try:
            user_data = UserCreate.model_validate(body)
        except ValidationError as e:
            raise RequestValidationError(e.errors())

        effective_store_id, scoped_store_id = _resolve_user_create_store_id(
            db,
            current_user,
            user_data.store_id,
        )

        if effective_store_id != user_data.store_id:
            user_data = user_data.model_copy(
                update={"store_id": effective_store_id}
            )

        return UserService(db).create_user(
            current_user.tenant_id,
            user_data,
            current_user_store_id=scoped_store_id,
        )

    # Multipart/form-data and URL-encoded handling
    form = await request.form()

    email_raw = form.get("email")
    full_name_raw = form.get("full_name")
    password_raw = form.get("password")
    phone_raw = form.get("phone")
    role_raw = form.get("role")
    role_id_raw = form.get("role_id")
    store_id_raw = form.get("store_id")
    pan_number_raw = form.get("pan_number")
    addhar_number_raw = form.get("addhar_number")

    pancard_val = form.get("pancard")
    addhar_card_val = form.get("addhar_card")
    profile_photo_val = form.get("profile_photo")

    # Save PAN card
    pancard_path = None
    if (
        hasattr(pancard_val, "filename")
        and hasattr(pancard_val, "read")
        and getattr(pancard_val, "filename", None)
    ):
        pancard_path = await _save_user_file(
            pancard_val,
            "pancard",
            max_size=5 * 1024 * 1024,
            allowed_exts={".pdf", ".jpg", ".jpeg", ".png"},
        )
    elif isinstance(pancard_val, str) and pancard_val.strip():
        pancard_path = pancard_val.strip()

    # Save Aadhaar card
    addhar_card_path = None
    if (
        hasattr(addhar_card_val, "filename")
        and hasattr(addhar_card_val, "read")
        and getattr(addhar_card_val, "filename", None)
    ):
        addhar_card_path = await _save_user_file(
            addhar_card_val,
            "addhar_card",
            max_size=5 * 1024 * 1024,
            allowed_exts={".pdf", ".jpg", ".jpeg", ".png"},
        )
    elif isinstance(addhar_card_val, str) and addhar_card_val.strip():
        addhar_card_path = addhar_card_val.strip()

    # Save profile photo
    profile_photo_path = None
    if (
        hasattr(profile_photo_val, "filename")
        and hasattr(profile_photo_val, "read")
        and getattr(profile_photo_val, "filename", None)
    ):
        profile_photo_path = await _save_user_file(
            profile_photo_val,
            "profile_photo",
            max_size=2 * 1024 * 1024,
            allowed_exts={".jpg", ".jpeg", ".png", ".webp"},
        )
    elif isinstance(profile_photo_val, str) and profile_photo_val.strip():
        profile_photo_path = profile_photo_val.strip()

    # Convert store_id and role_id if numeric strings
    parsed_store_id = None
    if store_id_raw is not None and str(store_id_raw).strip() != "":
        try:
            parsed_store_id = int(str(store_id_raw).strip())
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail="store_id must be an integer",
            )

    parsed_role_id = None
    if role_id_raw is not None and str(role_id_raw).strip() != "":
        try:
            parsed_role_id = int(str(role_id_raw).strip())
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail="role_id must be an integer",
            )

    clean_role_raw = (
        role_raw.strip()
        if role_raw and isinstance(role_raw, str) and role_raw.strip()
        else None
    )

    if not clean_role_raw and not parsed_role_id:
        clean_role_raw = "cashier"

    payload = {
        "email": email_raw,
        "full_name": full_name_raw,
        "password": password_raw,
        "phone": phone_raw,
        "role": clean_role_raw,
        "role_id": parsed_role_id,
        "store_id": parsed_store_id,
        "pan_number": pan_number_raw or None,
        "addhar_number": addhar_number_raw or None,
        "pancard": pancard_path,
        "addhar_card": addhar_card_path,
        "profile_photo": profile_photo_path,
    }

    try:
        user_data = UserCreate.model_validate(payload)
    except ValidationError as e:
        raise RequestValidationError(e.errors())

    effective_store_id, scoped_store_id = _resolve_user_create_store_id(
        db,
        current_user,
        user_data.store_id,
    )

    if effective_store_id != user_data.store_id:
        user_data = user_data.model_copy(
            update={"store_id": effective_store_id}
        )

    return UserService(db).create_user(
        current_user.tenant_id,
        user_data,
        current_user_store_id=scoped_store_id,
    )


@router.get(
    "",
    response_model=ListWithCountsResponse[UserResponse, BasicStatusCounts],
)
def list_users(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    include_inactive: bool = Query(False),
    store_id: Optional[int] = Query(None, description="Filter users by store ID"),
    current_user: User = Depends(require_permission("users:read")),
    db: Session = Depends(get_db),
):
    effective_store_id = resolve_effective_store_id(
        db,
        current_user,
        store_id,
        cross_store_msg="Access denied to users of this store",
        not_found_msg="Store not found",
    )

    return UserService(db).list_users_with_counts(
        tenant_id=current_user.tenant_id,
        page=page,
        page_size=page_size,
        include_inactive=include_inactive,
        store_id=effective_store_id,
    )


@router.get(
    "/me",
    response_model=UserResponse,
)
def get_my_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return UserService(db).get_user(
        current_user.tenant_id,
        current_user.id,
    )


@router.put(
    "/me",
    response_model=UserResponse,
)
@router.patch(
    "/me",
    response_model=UserResponse,
    include_in_schema=False,
)
def update_my_profile(
    data: MyProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return UserService(db).update_my_profile(
        current_user.tenant_id,
        current_user.id,
        data,
    )


@router.get(
    "/by-store",
    response_model=UsersByStoreResponse,
    summary="List Users Grouped By Store",
    description="Shows how many and which users are assigned to each store with store, role, active status, and search filters.",
)
def get_users_by_store(
    store_id: Optional[int] = Query(None, description="Filter by a specific Store ID"),
    role: Optional[str] = Query(None, description="Filter users by Role name (e.g. staff, manager, accountant, cashier)"),
    role_id: Optional[int] = Query(None, description="Filter users by Role ID"),
    is_active: Optional[bool] = Query(None, description="Filter users by active status (true/false)"),
    search: Optional[str] = Query(None, description="Search users by name, email, or phone number"),
    include_unassigned: bool = Query(True, description="Include unassigned/head office users (store_id=null)"),
    current_user: User = Depends(require_permission("users:read")),
    db: Session = Depends(get_db),
):
    staff_scope = (
        None
        if is_tenant_wide_authorized(current_user, db)
        else current_user.store_id
    )

    effective_store_id = resolve_effective_store_id(
        db,
        current_user,
        store_id,
        cross_store_msg="Access denied to another store",
        not_found_msg="Store not found or inactive",
    )

    return UserService(db).get_users_by_store(
        tenant_id=current_user.tenant_id,
        current_user_store_id=staff_scope,
        store_id=effective_store_id,
        role=role,
        role_id=role_id,
        is_active=is_active,
        search=search,
        include_unassigned=include_unassigned,
    )


@router.get(
    "/{user_id}",
    response_model=UserResponse,
)
def get_user(
    user_id: Annotated[int, Path(gt=0, le=999999, description="Target User ID")],
    current_user: User = Depends(require_permission("users:read")),
    db: Session = Depends(get_db),
):
    user, _ = _get_authorized_target_user(
        db,
        current_user,
        user_id,
    )
    return user


@router.put(
    "/{user_id}",
    response_model=UserResponse,
)
@router.patch(
    "/{user_id}",
    response_model=UserResponse,
    include_in_schema=False,
)
def update_user(
    user_id: Annotated[int, Path(gt=0, le=999999, description="Target User ID")],
    data: UserUpdate,
    current_user: User = Depends(require_permission("users:update")),
    db: Session = Depends(get_db),
):
    _, scoped_store_id = _get_authorized_target_user(
        db,
        current_user,
        user_id,
    )

    if (
        scoped_store_id is not None
        and data.store_id is not None
        and data.store_id != scoped_store_id
    ):
        raise ForbiddenException("Cannot reassign user to another store")

    if data.store_id is not None and scoped_store_id is None:
        resolve_authorized_store_id(
            db,
            current_user,
            data.store_id,
            allow_tenant_default=False,
            allow_unscoped_if_tenant_wide=True,
            require_active=False,
            not_found_msg="Store not found",
        )

    return UserService(db).update_user(
        current_user.tenant_id,
        user_id,
        data,
        current_user_store_id=scoped_store_id,
    )


@router.patch(
    "/{user_id}/status",
    response_model=UserResponse,
    summary="Update User Status",
    description="Activates or deactivates a user based on the is_active value.",
)
def update_user_status(
    user_id: Annotated[int, Path(gt=0, le=999999, description="Target User ID")],
    data: ActiveStatusUpdate,
    current_user: User = Depends(require_permission("users:update")),
    db: Session = Depends(get_db),
):
    _, scoped_store_id = _get_authorized_target_user(
        db,
        current_user,
        user_id,
    )

    return UserService(db).set_user_active(
        current_user.tenant_id,
        user_id,
        current_user.id,
        data.is_active,
        current_user_store_id=scoped_store_id,
    )


@router.delete(
    "/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    description="Deletes the user successfully and returns no response body.",
)
def delete_user(
    user_id: Annotated[int, Path(gt=0, le=999999, description="Target User ID")],
    current_user: User = Depends(require_permission("users:delete")),
    db: Session = Depends(get_db),
):
    _, scoped_store_id = _get_authorized_target_user(
        db,
        current_user,
        user_id,
    )

    UserService(db).delete_user(
        current_user.tenant_id,
        user_id,
        current_user.id,
        current_user_store_id=scoped_store_id,
    )


@router.post(
    "/{user_id}/assign-store",
    response_model=AssignStoreResponse,
    summary="Assign Store to User",
    description="Assigns or moves a user to a specific store within the tenant organization.",
)
@router.patch(
    "/{user_id}/assign-store",
    response_model=AssignStoreResponse,
    include_in_schema=False,
)
def assign_store(
    user_id: Annotated[int, Path(gt=0, le=999999, description="Target User ID")],
    data: AssignStoreRequest,
    current_user: User = Depends(require_permission("users:create")),
    db: Session = Depends(get_db),
):
    if not is_tenant_wide_authorized(current_user, db):
        raise ForbiddenException(
            "Only Store Owner or Tenant Admin can assign users to stores"
        )

    target_user = UserService(db).get_user(
        current_user.tenant_id,
        user_id,
    )

    if target_user.store_id is not None:
        enforce_single_store_access(
            db,
            current_user,
            target_user.store_id,
            cross_store_msg="Access denied to user of another store",
            not_found_msg="User not found",
        )

    authorized_store_id = resolve_authorized_store_id(
        db,
        current_user,
        data.store_id,
        allow_tenant_default=False,
        allow_unscoped_if_tenant_wide=False,
        require_active=False,
        cross_store_msg="Only Store Owner or Tenant Admin can assign users to stores",
        not_found_msg="Store not found",
    )

    user = UserService(db).assign_store(
        tenant_id=current_user.tenant_id,
        user_id=user_id,
        store_id=authorized_store_id,
    )

    store_name = user.store.name if getattr(user, "store", None) else None
    role_name = user.role.name if getattr(user, "role", None) else None

    return AssignStoreResponse(
        message="Store assigned successfully",
        user_id=user.id,
        store_id=user.store_id,
        store_name=store_name,
        role=role_name,
    )


@router.post(
    "/{user_id}/remove-store",
    response_model=RemoveStoreResponse,
    summary="Remove User from Store",
    description="Removes/unassigns a user from their currently assigned store, setting store_id to null.",
)
@router.patch(
    "/{user_id}/remove-store",
    response_model=RemoveStoreResponse,
    include_in_schema=False,
)
def remove_store(
    user_id: Annotated[int, Path(gt=0, le=999999, description="Target User ID")],
    data: Optional[RemoveStoreRequest] = None,
    current_user: User = Depends(require_permission("users:create")),
    db: Session = Depends(get_db),
):
    _, staff_scope = _get_authorized_target_user(
        db,
        current_user,
        user_id,
    )

    effective_store_id = data.store_id if data else None

    if staff_scope is not None:
        if effective_store_id is not None and effective_store_id != staff_scope:
            raise ForbiddenException(
                "You can only remove users from your assigned store"
            )
        effective_store_id = staff_scope

    elif effective_store_id is None:
        effective_store_id = resolve_effective_store_id(
            db,
            current_user,
            None,
            not_found_msg="Store not found",
        )

    user, previous_store_id = UserService(db).remove_store(
        tenant_id=current_user.tenant_id,
        user_id=user_id,
        store_id=effective_store_id,
        current_user_store_id=staff_scope,
    )

    role_name = user.role.name if getattr(user, "role", None) else None

    return RemoveStoreResponse(
        message="User removed from store successfully",
        user_id=user.id,
        store_id=user.store_id,
        previous_store_id=previous_store_id,
        role=role_name,
    )
