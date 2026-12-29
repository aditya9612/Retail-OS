
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
import secrets

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import ExpiredSignatureError, JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import AppException, ForbiddenException, NotFoundException, UnauthorizedException
from app.core.redis_client import get_redis
from app.core.tenant import (
    get_request_store_id_ctx,
    set_current_store_id,
    set_current_tenant_id,
    set_current_user_id,
    set_request_store_id_ctx,
)
from app.models.user import User


settings = get_settings()

pwd_context = CryptContext(
    schemes=["bcrypt"],
    deprecated="auto",
)

# One shared Swagger Authorize input for Admin and Super Admin.
# Backend authentication remains separate in the dependencies below.
security_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="RetailOSBearer",
    description="Paste Admin or Super Admin access token",
)

super_admin_security_scheme = security_scheme


def verify_password(
    plain_password: str,
    hashed_password: str,
) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def create_access_token(
    data: Dict[str, Any],
    expires_delta: Optional[timedelta] = None,
) -> str:
    to_encode = data.copy()

    expire = datetime.now(timezone.utc) + (
        expires_delta
        or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )

    to_encode.update(
        {
            "exp": expire,
            "iat": datetime.now(timezone.utc),
            "jti": secrets.token_urlsafe(32),
            "type": "access",
        }
    )

    return jwt.encode(
        to_encode,
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )


def create_refresh_token(
    data: Dict[str, Any],
) -> str:
    to_encode = data.copy()

    expire = datetime.now(timezone.utc) + timedelta(
        days=settings.REFRESH_TOKEN_EXPIRE_DAYS
    )

    to_encode.update(
        {
            "exp": expire,
            "iat": datetime.now(timezone.utc),
            "jti": secrets.token_urlsafe(32),
            "type": "refresh",
        }
    )

    return jwt.encode(
        to_encode,
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )


def create_super_admin_access_token(
    data: Dict[str, Any],
    expires_delta: Optional[timedelta] = None,
) -> str:
    to_encode = data.copy()

    expire = datetime.now(timezone.utc) + (
        expires_delta
        or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )

    to_encode.update(
        {
            "exp": expire,
            "iat": datetime.now(timezone.utc),
            "jti": secrets.token_urlsafe(32),
            "type": "super_admin_access",
        }
    )

    return jwt.encode(
        to_encode,
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )


def create_super_admin_refresh_token(
    data: Dict[str, Any],
) -> str:
    to_encode = data.copy()

    expire = datetime.now(timezone.utc) + timedelta(
        days=settings.REFRESH_TOKEN_EXPIRE_DAYS
    )

    to_encode.update(
        {
            "exp": expire,
            "iat": datetime.now(timezone.utc),
            "jti": secrets.token_urlsafe(32),
            "type": "super_admin_refresh",
        }
    )

    return jwt.encode(
        to_encode,
        settings.SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )


def decode_token(
    token: str,
) -> Dict[str, Any]:
    try:
        return jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
    except ExpiredSignatureError as exc:
        raise UnauthorizedException(
            "Access token expired. Please login again and authorize with your new token."
        ) from exc
    except JWTError as exc:
        raise UnauthorizedException(
            "Invalid access token. Please login again if necessary."
        ) from exc


def is_token_blacklisted(
    token: str,
) -> bool:
    payload = decode_token(token)

    jti = payload.get("jti")

    if not jti:
        return False

    try:
        redis = get_redis()
        return bool(
            redis.exists(f"auth:blacklist:{jti}")
        )
    except Exception:
        return False


def blacklist_token(
    token: str,
) -> None:
    payload = decode_token(token)

    jti = payload.get("jti")
    exp = payload.get("exp")

    if not jti or not exp:
        return

    expires_at = int(exp)
    now = int(datetime.now(timezone.utc).timestamp())
    ttl = expires_at - now

    if ttl <= 0:
        return

    try:
        redis = get_redis()
        redis.setex(
            f"auth:blacklist:{jti}",
            ttl,
            "1",
        )
    except Exception:
        pass


def parse_store_id_header(raw_value: Optional[str]) -> Optional[int]:
    """Parse optional X-Store-Id header into a positive integer or None."""
    if raw_value is None:
        return None

    cleaned = str(raw_value).strip()

    if not cleaned or cleaned.lower() in {"all", "null", "none", "undefined"}:
        return None

    try:
        parsed = int(cleaned)
    except (TypeError, ValueError) as exc:
        raise AppException(
            "Invalid X-Store-Id header: must be a positive integer",
            status_code=422,
        ) from exc

    if parsed <= 0:
        raise AppException(
            "Invalid X-Store-Id header: must be a positive integer",
            status_code=422,
        )

    return parsed


def get_current_user(
    request: Request,
    credentials: Optional[
        HTTPAuthorizationCredentials
    ] = Depends(security_scheme),
    db: Session = Depends(get_db),
) -> User:
    token = credentials.credentials if credentials else None

    if not token and request is not None:
        token = request.query_params.get("token")

    if not token:
        raise UnauthorizedException()

    payload = decode_token(token)

    if payload.get("type") != "access":
        raise UnauthorizedException("Invalid token type")

    jti = payload.get("jti")

    if not jti:
        raise UnauthorizedException("Invalid access token")

    if is_token_blacklisted(token):
        raise UnauthorizedException("Token has been revoked")

    user_id = payload.get("sub")
    tenant_id = payload.get("tenant_id")

    if not user_id:
        raise UnauthorizedException()

    if str(payload.get("role", "")).lower() == "customer":
        raise ForbiddenException("Customer tokens cannot access staff endpoints")

    try:
        user_id = int(user_id)
    except (TypeError, ValueError) as exc:
        raise UnauthorizedException("Invalid user ID") from exc

    try:
        if tenant_id is not None:
            tenant_id = int(tenant_id)
    except (TypeError, ValueError) as exc:
        raise UnauthorizedException("Invalid tenant ID") from exc

    user = (
        db.query(User)
        .filter(
            User.id == user_id,
            User.is_active.is_(True),
            User.is_deleted.is_(False),
        )
        .first()
    )

    if not user:
        raise UnauthorizedException("User not found")

    if user.tenant_id != tenant_id:
        raise UnauthorizedException("Invalid tenant context")

    if user.tenant_id is None:
        raise UnauthorizedException("Invalid tenant user account")

    from app.models.tenant import Tenant

    tenant = (
        db.query(Tenant)
        .filter(
            Tenant.id == user.tenant_id,
            Tenant.is_active.is_(True),
        )
        .first()
    )

    if not tenant:
        raise UnauthorizedException("Tenant account is disabled")

    assigned_store_ids = get_user_assigned_store_ids(user, db)
    if assigned_store_ids:
        from app.models.store import Store

        active_store = (
            db.query(Store.id)
            .filter(
                Store.id.in_(assigned_store_ids),
                Store.tenant_id == user.tenant_id,
                Store.is_active.is_(True),
            )
            .first()
        )

        if not active_store:
            raise UnauthorizedException("Store account is disabled")

    header_store_id = parse_store_id_header(
        request.headers.get("x-store-id") if request is not None else None
    )

    set_current_user_id(user.id)
    set_current_tenant_id(user.tenant_id)
    set_current_store_id(user.store_id)
    set_request_store_id_ctx(header_store_id)

    return user


def get_current_user_ws(token: str, db: Session) -> User:
    """Authenticate a staff user from a WebSocket query token."""
    if not token:
        raise UnauthorizedException("Missing authentication token")

    payload = decode_token(token)

    if payload.get("type") != "access":
        raise UnauthorizedException("Invalid token type")

    if not payload.get("jti"):
        raise UnauthorizedException("Invalid access token")

    if is_token_blacklisted(token):
        raise UnauthorizedException("Token has been revoked")

    user_id = payload.get("sub")
    tenant_id = payload.get("tenant_id")

    if not user_id:
        raise UnauthorizedException()

    if str(payload.get("role", "")).lower() == "customer":
        raise ForbiddenException("Customer tokens cannot access staff endpoints")

    try:
        user_id = int(user_id)
        if tenant_id is not None:
            tenant_id = int(tenant_id)
    except (TypeError, ValueError) as exc:
        raise UnauthorizedException("Invalid token claims") from exc

    user = (
        db.query(User)
        .filter(
            User.id == user_id,
            User.is_active.is_(True),
            User.is_deleted.is_(False),
        )
        .first()
    )
    if not user or user.tenant_id is None or user.tenant_id != tenant_id:
        raise UnauthorizedException("User not found or invalid tenant context")

    from app.models.tenant import Tenant

    tenant = (
        db.query(Tenant)
        .filter(
            Tenant.id == user.tenant_id,
            Tenant.is_active.is_(True),
        )
        .first()
    )
    if not tenant:
        raise UnauthorizedException("Tenant account is disabled")

    set_current_user_id(user.id)
    set_current_tenant_id(user.tenant_id)
    set_current_store_id(user.store_id)

    return user


def get_current_super_admin(
    credentials: Optional[
        HTTPAuthorizationCredentials
    ] = Depends(super_admin_security_scheme),
    db: Session = Depends(get_db),
):
    from app.models.super_admin import SuperAdmin

    if not credentials:
        raise UnauthorizedException("Super Admin authentication required")

    token = credentials.credentials
    payload = decode_token(token)

    if payload.get("type") != "super_admin_access":
        raise UnauthorizedException("Invalid SuperAdmin token type")

    if is_token_blacklisted(token):
        raise UnauthorizedException("SuperAdmin token has been revoked")

    if payload.get("role") != "SUPERADMIN":
        raise UnauthorizedException("Invalid SuperAdmin role")

    super_admin_id = payload.get("sub")

    if not super_admin_id:
        raise UnauthorizedException("Invalid SuperAdmin token")

    try:
        super_admin_id = int(super_admin_id)
    except (TypeError, ValueError) as exc:
        raise UnauthorizedException("Invalid SuperAdmin ID") from exc

    super_admin = (
        db.query(SuperAdmin)
        .filter(
            SuperAdmin.id == super_admin_id,
            SuperAdmin.is_active.is_(True),
        )
        .first()
    )

    if not super_admin:
        raise UnauthorizedException("SuperAdmin not found")

    return super_admin


def has_permission(
    perms: list[str] | tuple[str, ...] | None,
    required: str,
) -> bool:
    """Check whether a role permission list satisfies a required permission code."""
    if not perms:
        return False

    if "*" in perms or required in perms:
        return True

    if ":" not in required:
        return False

    module, action = required.split(":", 1)

    if action in ("create", "update", "delete") and f"{module}:write" in perms:
        return True

    if action == "write" and any(
        f"{module}:{op}" in perms
        for op in ("create", "update", "delete")
    ):
        return True

    return False


def require_permission(*permissions: str):
    def checker(
        user: User = Depends(get_current_user),
    ) -> User:
        perms = user.role.permissions if user.role else []

        if "*" in perms or (
            user.role
            and user.role.name.lower() in ["admin", "owner", "superadmin"]
        ):
            return user

        for permission in permissions:
            if has_permission(perms, permission):
                return user

        # Backward compatibility for existing owner and admin roles in DB.
        if user.role and user.role.name in ["admin", "owner"] and any(
            permission.startswith(
                ("dashboard:", "ecommerce:", "reviews:", "suppliers:")
            )
            for permission in permissions
        ):
            return user

        # Backward compatibility for pos:shift_manage.
        if user.role and user.role.name in ["admin", "owner"] and (
            "pos:shift_manage" in permissions
        ):
            return user

        primary_perm = permissions[0] if permissions else ""

        raise ForbiddenException(
            f"Missing permission: {primary_perm}"
        )

    return checker


def require_roles(*roles: str):
    def checker(
        user: User = Depends(get_current_user),
    ) -> User:
        if user.role:
            user_role_lower = user.role.name.lower()
            allowed_roles_lower = [role.lower() for role in roles]

            if (
                user_role_lower in allowed_roles_lower
                or user_role_lower == "superadmin"
                or (user.role.permissions and "*" in user.role.permissions)
            ):
                return user

        raise ForbiddenException("Insufficient role")

    return checker


def require_operational_write(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    from app.services.saas_access_service import SaaSSubscriptionAccessService

    SaaSSubscriptionAccessService(db).require_operational_write_access(user)

    return user


def is_tenant_wide_authorized(
    user: Optional[User],
    db: Optional[Session] = None,
) -> bool:
    """
    Returns True only if the user has verified tenant-wide administrative authority.
    A user with store_id=None alone is NOT proof of tenant-wide privilege.
    """
    if not user:
        return False

    role = getattr(user, "role", None)

    if not role and db is not None and getattr(user, "role_id", None):
        from app.models.role import Role

        role = db.query(Role).filter(Role.id == user.role_id).first()

    if not role and getattr(user, "_sa_instance_state", None):
        try:
            session = user._sa_instance_state.session

            if session and getattr(user, "role_id", None):
                from app.models.role import Role

                role = session.query(Role).filter(
                    Role.id == user.role_id
                ).first()
        except Exception:
            pass

    if role:
        role_name = getattr(role, "name", "")

        if role_name and str(role_name).lower() in (
            "owner",
            "admin",
            "superadmin",
        ):
            return True

        permissions = getattr(role, "permissions", None) or []

        if "*" in permissions:
            return True

    return False


def get_user_assigned_store_ids(
    user: Optional[User],
    db: Optional[Session] = None,
) -> list[int]:
    """Return all deduplicated store IDs assigned to a user (primary store_id first)."""
    if not user:
        return []

    ids: list[int] = []
    primary_sid = getattr(user, "store_id", None)
    if primary_sid is not None:
        ids.append(int(primary_sid))

    for ua in getattr(user, "store_assignments", None) or []:
        sid = getattr(ua, "store_id", None)
        if sid is not None and int(sid) not in ids:
            ids.append(int(sid))

    user_id = getattr(user, "id", None)
    if db is not None and user_id is not None:
        try:
            from app.models.user_store import UserStore

            rows = (
                db.query(UserStore.store_id)
                .filter(UserStore.user_id == user_id)
                .order_by(UserStore.is_primary.desc(), UserStore.id.asc())
                .all()
            )
            for (sid,) in rows:
                if sid is not None and int(sid) not in ids:
                    ids.append(int(sid))
        except Exception:
            pass

    return ids


def resolve_authorized_store_id(
    db: Session,
    user: Optional[User],
    requested_store_id: Optional[int] = None,
    *,
    allow_tenant_default: bool = False,
    require_active: bool = True,
    missing_store_msg: str = "Access denied: user has no assigned store",
    cross_store_msg: str = "Access denied: cannot access another store",
    not_found_msg: Optional[str] = None,
    missing_store_is_forbidden: bool = True,
    allow_unscoped_if_tenant_wide: bool = False,
    use_header_fallback: bool = True,
) -> Optional[int]:
    """
    Resolve and validate the effective store ID for the authenticated user.
    Supports both single-store and multi-store staff assignments.
    """
    from app.models.store import Store

    if not user or user.tenant_id is None:
        raise ForbiddenException("Access denied: tenant context required")

    effective_requested = requested_store_id

    if effective_requested is None and use_header_fallback:
        effective_requested = get_request_store_id_ctx()

    tenant_wide = is_tenant_wide_authorized(user, db)

    if not tenant_wide:
        assigned_ids = get_user_assigned_store_ids(user, db)
        if not assigned_ids:
            if missing_store_is_forbidden:
                raise ForbiddenException(missing_store_msg)

            raise AppException(missing_store_msg)

        if effective_requested is not None:
            req_sid = int(effective_requested)
            if req_sid not in assigned_ids:
                raise ForbiddenException(cross_store_msg)
            if len(assigned_ids) > 1 and require_active:
                active_ok = (
                    db.query(Store.id)
                    .filter(
                        Store.id == req_sid,
                        Store.tenant_id == user.tenant_id,
                        Store.is_active.is_(True),
                    )
                    .first()
                )
                if not active_ok:
                    raise NotFoundException(not_found_msg or f"Store {req_sid} not found")
            return req_sid

        if user.store_id is not None and int(user.store_id) in assigned_ids:
            return int(user.store_id)
        return int(assigned_ids[0])

    if effective_requested is not None:
        effective_store_id = effective_requested
    elif allow_unscoped_if_tenant_wide and not allow_tenant_default:
        return None
    else:
        effective_store_id = user.store_id

    if effective_store_id is None and allow_tenant_default:
        default_store = (
            db.query(Store)
            .filter(
                Store.tenant_id == user.tenant_id,
                Store.is_active.is_(True),
            )
            .order_by(Store.is_main.desc(), Store.id.asc())
            .first()
        )

        if default_store:
            effective_store_id = default_store.id

    if effective_store_id is None:
        if allow_unscoped_if_tenant_wide:
            return None

        raise AppException("store_id is required")

    store_query = db.query(Store).filter(
        Store.id == effective_store_id,
        Store.tenant_id == user.tenant_id,
    )

    if require_active:
        store_query = store_query.filter(Store.is_active.is_(True))

    if not store_query.first():
        raise NotFoundException(
            not_found_msg or f"Store {effective_store_id} not found"
        )

    return int(effective_store_id)


def resolve_effective_store_id(
    db: Session,
    user: Optional[User],
    requested_store_id: Optional[int] = None,
    *,
    require_active: bool = False,
    missing_store_msg: str = "Access denied: user has no assigned store",
    cross_store_msg: str = "Access denied: cannot access another store",
    not_found_msg: Optional[str] = None,
    use_header_fallback: bool = True,
) -> Optional[int]:
    """
    Standardized helper for read/list/analytics endpoints.
    """
    return resolve_authorized_store_id(
        db,
        user,
        requested_store_id,
        allow_tenant_default=False,
        allow_unscoped_if_tenant_wide=True,
        require_active=require_active,
        missing_store_msg=missing_store_msg,
        cross_store_msg=cross_store_msg,
        not_found_msg=not_found_msg,
        use_header_fallback=use_header_fallback,
    )


def resolve_effective_store_ids(
    db: Session,
    user: Optional[User],
    requested_store_id: Optional[int] = None,
    *,
    require_active: bool = False,
    missing_store_msg: str = "Access denied: user has no assigned store",
    cross_store_msg: str = "Access denied: cannot access another store",
    not_found_msg: Optional[str] = None,
    use_header_fallback: bool = True,
) -> Optional[list[int]]:
    """
    Resolve all accessible store IDs for list/multi-store endpoints.
    Returns None for unscoped tenant-wide admins, or a list of allowed store IDs.
    """
    if not user or user.tenant_id is None:
        raise ForbiddenException("Access denied: tenant context required")

    effective_requested = requested_store_id
    if effective_requested is None and use_header_fallback:
        effective_requested = get_request_store_id_ctx()

    if is_tenant_wide_authorized(user, db):
        single = resolve_effective_store_id(
            db,
            user,
            requested_store_id,
            require_active=require_active,
            missing_store_msg=missing_store_msg,
            cross_store_msg=cross_store_msg,
            not_found_msg=not_found_msg,
            use_header_fallback=use_header_fallback,
        )
        return [single] if single is not None else None

    assigned_ids = get_user_assigned_store_ids(user, db)
    if not assigned_ids:
        raise ForbiddenException(missing_store_msg)

    if effective_requested is not None:
        req_sid = int(effective_requested)
        if req_sid not in assigned_ids:
            raise ForbiddenException(cross_store_msg)
        return [req_sid]

    return assigned_ids


def enforce_single_store_access(
    db: Session,
    user: Optional[User],
    record_store_id: Optional[int],
    *,
    alt_record_store_id: Optional[int] = None,
    active_store_id: Optional[int] = None,
    cross_store_msg: str = "Access denied: cannot access record of another store",
    not_found_msg: str = "Record not found",
) -> None:
    """
    Enforce single-record store isolation for detail/update/delete routes.
    """
    if not user or user.tenant_id is None:
        raise ForbiddenException("Access denied: tenant context required")

    valid_ids = {
        store_id
        for store_id in (record_store_id, alt_record_store_id)
        if store_id is not None
    }

    if not is_tenant_wide_authorized(user, db):
        assigned_ids = set(get_user_assigned_store_ids(user, db))
        if not assigned_ids:
            raise ForbiddenException("Access denied: user has no assigned store")

        if not valid_ids or not (assigned_ids & valid_ids):
            raise ForbiddenException(cross_store_msg)

        effective_active = (
            active_store_id if active_store_id is not None else get_request_store_id_ctx()
        )
        if effective_active is not None:
            active_int = int(effective_active)
            if active_int not in assigned_ids:
                raise ForbiddenException(cross_store_msg)
            if active_int not in valid_ids:
                raise NotFoundException(not_found_msg)

        return

    scoped_store_id = resolve_effective_store_id(
        db,
        user,
        active_store_id,
        cross_store_msg=cross_store_msg,
    )

    if scoped_store_id is not None and scoped_store_id not in valid_ids:
        raise NotFoundException(not_found_msg)


def get_current_customer(
    request: Request = None,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: Session = Depends(get_db),
):
    from app.models.customer import Customer

    token = credentials.credentials if credentials else None

    if not token and request is not None:
        token = request.query_params.get("token")

    if not token:
        raise UnauthorizedException("Authentication token required")

    payload = decode_token(token)

    if payload.get("type") != "access":
        raise UnauthorizedException("Invalid token type")

    if is_token_blacklisted(token):
        raise UnauthorizedException("Token has been revoked")

    role = str(payload.get("role", "")).lower()

    if role != "customer":
        admin_user = get_current_user(
            request=request,
            credentials=credentials,
            db=db,
        )

        if not is_tenant_wide_authorized(admin_user, db):
            raise ForbiddenException("Access restricted to customers")

        req_customer_id: Optional[int] = None

        if request is not None:
            raw_cid = (
                request.query_params.get("customer_id")
                or request.headers.get("X-Customer-Id")
            )

            if raw_cid is not None and str(raw_cid).strip() != "":
                try:
                    req_customer_id = int(str(raw_cid).strip())

                    if req_customer_id <= 0:
                        raise ValueError("Invalid customer_id")

                except (TypeError, ValueError) as exc:
                    raise AppException("Invalid customer_id") from exc

        if req_customer_id is not None:
            customer = (
                db.query(Customer)
                .filter(
                    Customer.id == req_customer_id,
                    Customer.tenant_id == admin_user.tenant_id,
                    Customer.status == "active",
                )
                .first()
            )

            if not customer:
                raise NotFoundException(
                    f"Active customer {req_customer_id} not found"
                )

            return customer

        customer = None

        if admin_user.phone:
            customer = (
                db.query(Customer)
                .filter(
                    Customer.phone == admin_user.phone,
                    Customer.tenant_id == admin_user.tenant_id,
                    Customer.status == "active",
                )
                .first()
            )

        if not customer and admin_user.email:
            customer = (
                db.query(Customer)
                .filter(
                    Customer.email == admin_user.email,
                    Customer.tenant_id == admin_user.tenant_id,
                    Customer.status == "active",
                )
                .first()
            )

        if not customer:
            customer = (
                db.query(Customer)
                .filter(
                    Customer.tenant_id == admin_user.tenant_id,
                    Customer.status == "active",
                )
                .order_by(Customer.id.asc())
                .first()
            )

        if not customer:
            candidate_phone = admin_user.phone or (
                f"98{((admin_user.id * 123457) % 80000000 + 10203040):08d}"
            )

            existing_phone = (
                db.query(Customer.id)
                .filter(
                    Customer.tenant_id == admin_user.tenant_id,
                    Customer.phone == candidate_phone,
                )
                .first()
            )

            if existing_phone:
                candidate_phone = (
                    f"9{secrets.randbelow(900000000) + 100000000}"
                )

            candidate_email = admin_user.email

            if candidate_email:
                existing_email = (
                    db.query(Customer.id)
                    .filter(
                        Customer.tenant_id == admin_user.tenant_id,
                        Customer.email == candidate_email,
                    )
                    .first()
                )

                if existing_email:
                    candidate_email = None

            customer = Customer(
                tenant_id=admin_user.tenant_id,
                name=admin_user.full_name or "Admin Preview Customer",
                email=candidate_email,
                phone=candidate_phone,
                status="active",
            )

            db.add(customer)
            db.commit()
            db.refresh(customer)

        return customer

    customer_id = payload.get("customer_id") or payload.get("sub")
    tenant_id = payload.get("tenant_id")

    if not customer_id:
        raise UnauthorizedException("Invalid customer ID")

    try:
        customer_id = int(customer_id)
    except (TypeError, ValueError) as exc:
        raise UnauthorizedException("Invalid customer ID") from exc

    customer = (
        db.query(Customer)
        .filter(
            Customer.id == customer_id,
            Customer.tenant_id == tenant_id,
            Customer.status == "active",
        )
        .first()
    )

    if not customer:
        phone = payload.get("phone")

        if phone:
            customer = (
                db.query(Customer)
                .filter(
                    Customer.phone == phone,
                    Customer.tenant_id == tenant_id,
                    Customer.status == "active",
                )
                .first()
            )

        if not customer:
            from app.models.user import User

            user_rec = (
                db.query(User)
                .filter(
                    User.id == customer_id,
                    User.tenant_id == tenant_id,
                )
                .first()
            )

            if user_rec and user_rec.phone:
                customer = (
                    db.query(Customer)
                    .filter(
                        Customer.phone == user_rec.phone,
                        Customer.tenant_id == tenant_id,
                        Customer.status == "active",
                    )
                    .first()
                )

    if not customer:
        raise UnauthorizedException(
            "Customer account not found or inactive"
        )

    return customer


def get_authenticated_entity(
    request: Request = None,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    db: Session = Depends(get_db),
):
    """Returns either authenticated User or Customer based on token role."""
    token = credentials.credentials if credentials else None

    if not token and request is not None:
        token = request.query_params.get("token")

    if not token:
        raise UnauthorizedException("Authentication token required")

    payload = decode_token(token)

    if payload.get("type") != "access":
        raise UnauthorizedException("Invalid token type")

    if is_token_blacklisted(token):
        raise UnauthorizedException("Token has been revoked")

    role = payload.get("role")

    if role == "customer":
        customer_id = payload.get("customer_id") or payload.get("sub")
        tenant_id = payload.get("tenant_id")

        from app.models.customer import Customer

        customer = (
            db.query(Customer)
            .filter(
                Customer.id == int(customer_id),
                Customer.tenant_id == int(tenant_id),
                Customer.status == "active",
            )
            .first()
        )

        if not customer:
            raise UnauthorizedException(
                "Customer account not found or inactive"
            )

        if customer.tenant_id:
            set_current_tenant_id(customer.tenant_id)

        set_request_store_id_ctx(None)

        return customer

    return get_current_user(
        request=request,
        credentials=credentials,
        db=db,
    )
