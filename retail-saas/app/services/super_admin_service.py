from datetime import datetime, timedelta, timezone
from typing import Optional, Union, Tuple, List, Dict, Any
import math
import os
import re
import secrets
import time
import json
from dateutil.relativedelta import relativedelta
from sqlalchemy import case, func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.exceptions import (
    AppException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
    UnauthorizedException,
)
from app.core.logger import logger
from app.core.security import (
    create_access_token,
    create_super_admin_access_token,
    create_super_admin_refresh_token,
    get_password_hash,
    verify_password,
)
from decimal import Decimal
from app.models.audit_log import AuditLog
from app.models.role import Role
from app.models.saas_billing import SaaSInvoice, SaaSPlan, SaaSSubscription, SaaSUPITransaction
from app.models.store import Store
from app.models.super_admin import SuperAdmin
from app.models.tenant import Tenant
from app.models.user import User
from app.models.saas_plan_entitlement import EntitlementDimension, SaaSPlanEntitlement
from app.schemas.saas_entitlement import (
    LimitItemDetail,
    PlanLimitsConfigureRequest,
    PlanLimitsConfigureResponse,
    SaaSPlanEntitlementCreate,
    SaaSPlanEntitlementUpdate,
)
from app.schemas.saas_invoice import SaaSInvoiceResponse
from app.schemas.saas_plan import (
    SaaSPlanCreate,
    SaaSPlanUpdate,
)
from app.schemas.saas_upi import UPITransactionResponse
from app.schemas.super_admin import (
    BroadcastAnnouncementRequest,
    BroadcastAnnouncementResponse,
    SuperAdminAuditLogItem,
    SuperAdminAuditLogListResponse,
    SuperAdminChangePassword,
    SuperAdminCreate,
    SuperAdminEntitlementUsage,
    SuperAdminExtendTrialRequest,
    SuperAdminInvoiceListItem,
    SuperAdminLogin,
    SuperAdminOTPSend,
    SuperAdminOTPSendResponse,
    SuperAdminOTPVerify,
    SuperAdminOverridePlanRequest,
    SuperAdminPINLogin,
    SuperAdminPINReset,
    SuperAdminPINSetup,
    SuperAdminPINSetupResponse,
    SuperAdminPlanSummary,
    SuperAdminProfileUpdate,
    SuperAdminStoreOwnerCreate,
    SuperAdminStoreOwnerUpdate,
    SuperAdminSubscriptionDetailInfo,
    SuperAdminSubscriptionListItem,
    SuperAdminTenantSummary,
    SuperAdminUpdate,
    SystemHealthComponent,
    SystemHealthResponse,
    TenantImpersonationResponse,
    _validate_pin_value,
    _validate_super_admin_full_name,
)
from app.schemas.category import CategoryTemplateType
from app.services.audit_service import AuditService
from app.services.category_service import CategoryService
from app.services.saas_entitlement_service import SaaSEntitlementService
from app.services.saas_subscription_service import SaaSSubscriptionService
from app.utils.constants import DEFAULT_ROLE_PERMISSIONS, DEFAULT_ROLE_DESCRIPTIONS, UserRole
from app.repositories.user_repo import UserRepository
from app.utils.phone import normalize_phone_number
from app.utils.validators import validate_email_address

_IN_MEMORY_OTP_STORE: Dict[str, Tuple[str, datetime]] = {}
_IN_MEMORY_RATE_STORE: Dict[str, Tuple[int, float]] = {}
_GLOBAL_ANNOUNCEMENT_STORE: Dict[str, Any] = {}


def seed_initial_super_admin(db: Optional[Session] = None) -> Optional[SuperAdmin]:
    """
    Auto-seeds the primary Root Super Admin from environment settings on startup
    only when the super_admins table is empty.
    """
    settings = get_settings()
    email = (
        getattr(settings, "SUPER_ADMIN_EMAIL", "")
        or os.getenv("SUPER_ADMIN_EMAIL", "")
        or os.getenv("SUPER_ADMIN_BOOTSTRAP_EMAIL", "")
    ).strip()
    full_name = (
        getattr(settings, "SUPER_ADMIN_NAME", "")
        or os.getenv("SUPER_ADMIN_NAME", "")
        or os.getenv("SUPER_ADMIN_BOOTSTRAP_NAME", "")
        or "Platform Admin"
    ).strip()
    phone_raw = (
        getattr(settings, "SUPER_ADMIN_PHONE", "")
        or os.getenv("SUPER_ADMIN_PHONE", "")
        or os.getenv("SUPER_ADMIN_BOOTSTRAP_PHONE", "")
    ).strip()
    pin_raw = (
        getattr(settings, "SUPER_ADMIN_PIN", "")
        or os.getenv("SUPER_ADMIN_PIN", "")
        or os.getenv("SUPER_ADMIN_BOOTSTRAP_PIN", "")
    ).strip()
    password_raw = (
        getattr(settings, "SUPER_ADMIN_PASSWORD", "")
        or os.getenv("SUPER_ADMIN_PASSWORD", "")
        or os.getenv("SUPER_ADMIN_BOOTSTRAP_PASSWORD", "")
    ).strip()

    if not email or (not pin_raw and not password_raw):
        return None

    own_session = db is None
    session = db or SessionLocal()
    try:
        if session.query(SuperAdmin.id).first() is not None:
            return None

        clean_email = validate_email_address(
            email,
            field_name="Super admin email",
            required=True,
        )
        clean_name = _validate_super_admin_full_name(full_name)
        clean_phone = normalize_phone_number(phone_raw) if phone_raw else None
        clean_pin = _validate_pin_value(pin_raw) if pin_raw else None

        if password_raw:
            if len(password_raw) < 8 or any(ch.isspace() for ch in password_raw):
                raise ValueError(
                    "SUPER_ADMIN_PASSWORD must be at least 8 characters with no whitespace"
                )
            hashed_password = get_password_hash(password_raw)
        else:
            hashed_password = get_password_hash(secrets.token_urlsafe(24))

        super_admin = SuperAdmin(
            email=clean_email,
            full_name=clean_name,
            hashed_password=hashed_password,
            phone=clean_phone,
            pin_hash=get_password_hash(clean_pin) if clean_pin else None,
            pin_set_at=datetime.utcnow() if clean_pin else None,
            is_active=True,
            is_primary=True,
        )
        session.add(super_admin)
        session.commit()
        session.refresh(super_admin)
        logger.info("Initial primary Super Admin seeded: %s", super_admin.email)
        return super_admin
    except IntegrityError:
        session.rollback()
        logger.info("Initial primary Super Admin already exists (concurrent startup)")
        return None
    except Exception as exc:
        session.rollback()
        logger.warning("Failed to seed initial Super Admin from env: %s", exc)
        return None
    finally:
        if own_session:
            session.close()


class SuperAdminService:

    LOGIN_MAX_ATTEMPTS = 5
    LOGIN_WINDOW_SECONDS = 900
    PIN_MAX_ATTEMPTS = 5
    PIN_WINDOW_SECONDS = 900
    OTP_MAX_ATTEMPTS = 5
    OTP_WINDOW_SECONDS = 300

    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _clean_identifier(identifier: str) -> tuple[str, str]:
        clean_id = str(identifier).strip().lower()
        phone_clean = clean_id.replace(" ", "").replace("-", "")
        if phone_clean.startswith("+91"):
            phone_clean = phone_clean[3:]
        return clean_id, phone_clean

    def _find_by_identifier(self, identifier: str) -> Optional[SuperAdmin]:
        clean_id, phone_clean = self._clean_identifier(identifier)
        return (
            self.db.query(SuperAdmin)
            .filter(
                or_(
                    func.lower(SuperAdmin.email) == clean_id,
                    SuperAdmin.phone == clean_id,
                    SuperAdmin.phone == phone_clean,
                )
            )
            .first()
        )

    def _rate_key(self, scope: str, identifier: str) -> str:
        clean_id, _ = self._clean_identifier(identifier)
        return f"sa:rate:{scope}:{clean_id}"

    def _get_attempt_count(self, key: str) -> int:
        try:
            from app.core.redis_client import get_redis
            r = get_redis()
            val = r.get(key)
            if val is not None:
                return int(val)
        except Exception:
            pass
        entry = _IN_MEMORY_RATE_STORE.get(key)
        if not entry:
            return 0
        count, expires_at = entry
        if time.time() > expires_at:
            _IN_MEMORY_RATE_STORE.pop(key, None)
            return 0
        return count

    def _record_failed_attempt(
        self,
        scope: str,
        identifier: str,
        window_seconds: int,
    ) -> int:
        key = self._rate_key(scope, identifier)
        try:
            from app.core.redis_client import get_redis
            r = get_redis()
            count = int(r.incr(key))
            if count == 1:
                r.expire(key, window_seconds)
            return count
        except Exception:
            pass

        now = time.time()
        entry = _IN_MEMORY_RATE_STORE.get(key)
        if not entry or now > entry[1]:
            count = 1
            expires_at = now + window_seconds
        else:
            count = entry[0] + 1
            expires_at = entry[1]
        _IN_MEMORY_RATE_STORE[key] = (count, expires_at)
        return count

    def _clear_failed_attempts(self, scope: str, identifier: str) -> None:
        key = self._rate_key(scope, identifier)
        try:
            from app.core.redis_client import get_redis
            get_redis().delete(key)
        except Exception:
            pass
        _IN_MEMORY_RATE_STORE.pop(key, None)

    def _check_lockout(
        self,
        scope: str,
        identifier: str,
        max_attempts: int,
        message: str,
    ) -> None:
        key = self._rate_key(scope, identifier)
        if self._get_attempt_count(key) >= max_attempts:
            raise UnauthorizedException(message)

    def create_super_admin(
        self,
        data: SuperAdminCreate,
        current_super_admin: Optional[SuperAdmin] = None,
    ) -> SuperAdmin:
        if current_super_admin is not None and not getattr(current_super_admin, "is_primary", False):
            raise ForbiddenException(
                "Only the primary Super Admin can create additional Super Admins"
            )

        existing = (
            self.db.query(SuperAdmin)
            .filter(
                func.lower(SuperAdmin.email)
                == data.email.lower()
            )
            .first()
        )

        if existing:
            raise ConflictException(
                "SuperAdmin with this email already exists"
            )

        if data.phone:
            existing_phone = (
                self.db.query(SuperAdmin)
                .filter(SuperAdmin.phone == data.phone)
                .first()
            )
            if existing_phone:
                raise ConflictException(
                    "SuperAdmin with this phone number already exists"
                )

        is_first = self.db.query(SuperAdmin.id).first() is None
        is_primary = bool(current_super_admin is None and is_first)
        raw_password = data.password or secrets.token_urlsafe(24)
        clean_pin = data.pin.strip() if data.pin else None

        super_admin = SuperAdmin(
            email=data.email,
            full_name=data.full_name,
            hashed_password=get_password_hash(raw_password),
            phone=data.phone,
            pin_hash=get_password_hash(clean_pin) if clean_pin else None,
            pin_set_at=datetime.utcnow() if clean_pin else None,
            is_active=True,
            is_primary=is_primary,
            created_by_id=current_super_admin.id if current_super_admin else None,
        )

        self.db.add(super_admin)
        self.db.commit()
        self.db.refresh(super_admin)

        return super_admin

    def login(
        self,
        data: SuperAdminLogin,
    ):
        ident = getattr(data, "identifier", None) or getattr(data, "email", None)
        if not ident:
            raise UnauthorizedException("Invalid email/phone or password")

        self._check_lockout(
            "login",
            ident,
            self.LOGIN_MAX_ATTEMPTS,
            "Too many failed login attempts. Please try again later.",
        )

        super_admin = self._find_by_identifier(ident)

        if not super_admin:
            self._record_failed_attempt("login", ident, self.LOGIN_WINDOW_SECONDS)
            raise UnauthorizedException(
                "Invalid email or password"
            )

        if not verify_password(
            data.password,
            super_admin.hashed_password,
        ):
            self._record_failed_attempt("login", ident, self.LOGIN_WINDOW_SECONDS)
            raise UnauthorizedException(
                "Invalid email or password"
            )

        if not super_admin.is_active:
            raise UnauthorizedException(
                "Super Admin account is disabled"
            )

        self._clear_failed_attempts("login", ident)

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

    def login_with_pin(
        self,
        data: SuperAdminPINLogin,
    ) -> dict:
        self._check_lockout(
            "pin",
            data.identifier,
            self.PIN_MAX_ATTEMPTS,
            "Too many failed PIN attempts. Please try again later.",
        )

        super_admin = self._find_by_identifier(data.identifier)

        if not super_admin:
            self._record_failed_attempt("pin", data.identifier, self.PIN_WINDOW_SECONDS)
            raise UnauthorizedException("Invalid credentials")

        if not super_admin.is_active:
            raise UnauthorizedException("Super Admin account is disabled")

        if not super_admin.pin_hash:
            raise AppException("Security PIN is not set for this account. Please set up a PIN first.")

        if not verify_password(data.pin.strip(), super_admin.pin_hash):
            self._record_failed_attempt("pin", data.identifier, self.PIN_WINDOW_SECONDS)
            raise UnauthorizedException("Invalid security PIN")

        self._clear_failed_attempts("pin", data.identifier)

        token_data = {
            "sub": str(super_admin.id),
            "role": "SUPERADMIN",
        }

        return {
            "access_token": create_super_admin_access_token(token_data),
            "refresh_token": create_super_admin_refresh_token(token_data),
            "token_type": "bearer",
        }

    def send_otp(
        self,
        data: SuperAdminOTPSend,
    ) -> dict:
        clean_id, _ = self._clean_identifier(data.identifier)
        super_admin = self._find_by_identifier(data.identifier)

        if not super_admin:
            raise NotFoundException("Super Admin account not found with this email or phone number")

        if not super_admin.is_active:
            raise UnauthorizedException("Super Admin account is disabled")

        settings = get_settings()
        is_dev_or_test = getattr(settings, "APP_ENV", "production").lower() in {
            "development",
            "dev",
            "testing",
            "test",
        }
        if getattr(settings, "AUTH_FIXED_OTP_ENABLED", False) or is_dev_or_test:
            otp = getattr(settings, "AUTH_FIXED_OTP", "123456")
        else:
            otp = f"{secrets.randbelow(1_000_000):06d}"

        self._clear_failed_attempts("otp", clean_id)

        stored = False
        try:
            from app.core.redis_client import get_redis
            r = get_redis()
            r.setex(f"sa:otp:{clean_id}", 300, otp)
            r.setex(f"sa:otp:id:{super_admin.id}", 300, otp)
            stored = True
        except Exception:
            pass

        if not stored:
            expires_at = datetime.utcnow() + timedelta(seconds=300)
            _IN_MEMORY_OTP_STORE[clean_id] = (otp, expires_at)
            _IN_MEMORY_OTP_STORE[f"id:{super_admin.id}"] = (otp, expires_at)

        expose_dev_otp = is_dev_or_test and getattr(settings, "AUTH_EXPOSE_OTP_IN_DEVELOPMENT", True)
        return {
            "message": f"OTP sent successfully to {data.identifier}",
            "expires_in": 300,
            "dev_otp": otp if expose_dev_otp else None,
        }

    def verify_otp_and_login(
        self,
        data: SuperAdminOTPVerify,
    ) -> dict:
        clean_id, _ = self._clean_identifier(data.identifier)
        super_admin = self._find_by_identifier(data.identifier)

        if not super_admin:
            raise UnauthorizedException("Invalid credentials")

        if not super_admin.is_active:
            raise UnauthorizedException("Super Admin account is disabled")

        if not self._verify_otp(clean_id, data.otp, super_admin_id=super_admin.id):
            raise UnauthorizedException("Invalid or expired OTP")

        token_data = {
            "sub": str(super_admin.id),
            "role": "SUPERADMIN",
        }

        return {
            "access_token": create_super_admin_access_token(token_data),
            "refresh_token": create_super_admin_refresh_token(token_data),
            "token_type": "bearer",
        }

    def _invalidate_otp(self, clean_id: str, super_admin_id: Optional[int] = None) -> None:
        candidate_keys = [clean_id]
        if super_admin_id is not None:
            candidate_keys.append(f"id:{super_admin_id}")
        try:
            from app.core.redis_client import get_redis
            r = get_redis()
            for key_suffix in candidate_keys:
                r.delete(f"sa:otp:{key_suffix}")
        except Exception:
            pass
        for key_suffix in candidate_keys:
            _IN_MEMORY_OTP_STORE.pop(key_suffix, None)

    def _verify_otp(
        self,
        clean_id: str,
        otp: str,
        super_admin_id: Optional[int] = None,
    ) -> bool:
        self._check_lockout(
            "otp",
            clean_id,
            self.OTP_MAX_ATTEMPTS,
            "Too many invalid OTP attempts. Please request a new OTP.",
        )

        clean_otp = str(otp).strip()
        otp_valid = False
        candidate_keys = [clean_id]
        if super_admin_id is not None:
            candidate_keys.append(f"id:{super_admin_id}")

        try:
            from app.core.redis_client import get_redis
            r = get_redis()
            for key_suffix in candidate_keys:
                val = r.get(f"sa:otp:{key_suffix}")
                if val and str(val).strip() == clean_otp:
                    otp_valid = True
                    break
            if otp_valid:
                for key_suffix in candidate_keys:
                    r.delete(f"sa:otp:{key_suffix}")
        except Exception:
            pass

        if not otp_valid:
            for key_suffix in candidate_keys:
                if key_suffix in _IN_MEMORY_OTP_STORE:
                    stored_otp, expires = _IN_MEMORY_OTP_STORE[key_suffix]
                    if datetime.utcnow() <= expires and str(stored_otp).strip() == clean_otp:
                        otp_valid = True
                        break
            if otp_valid:
                for key_suffix in candidate_keys:
                    _IN_MEMORY_OTP_STORE.pop(key_suffix, None)

        if not otp_valid:
            settings = get_settings()
            is_fixed_allowed = (
                getattr(settings, "AUTH_FIXED_OTP_ENABLED", False)
                or getattr(settings, "APP_ENV", "production").lower() in ["development", "dev", "testing", "test"]
            )
            if is_fixed_allowed and clean_otp == getattr(settings, "AUTH_FIXED_OTP", "123456"):
                otp_valid = True

        if otp_valid:
            self._clear_failed_attempts("otp", clean_id)
        else:
            attempts = self._record_failed_attempt("otp", clean_id, self.OTP_WINDOW_SECONDS)
            if attempts >= self.OTP_MAX_ATTEMPTS:
                self._invalidate_otp(clean_id, super_admin_id=super_admin_id)
                raise UnauthorizedException(
                    "Too many invalid OTP attempts. Please request a new OTP."
                )

        return otp_valid

    def setup_pin(
        self,
        super_admin_id: Optional[int] = None,
        data: SuperAdminPINSetup = None,
        current_super_admin: Optional[SuperAdmin] = None,
    ) -> dict:
        super_admin = None
        if current_super_admin is not None:
            super_admin = current_super_admin
        elif super_admin_id is not None:
            super_admin = self.get_by_id(super_admin_id)
        elif data and data.identifier:
            super_admin = self._find_by_identifier(data.identifier)
            if not super_admin:
                raise NotFoundException("Super Admin not found with this email or mobile number")

        if not super_admin:
            raise AppException("Please provide mobile number or email in 'identifier'")

        if not super_admin.is_active:
            raise UnauthorizedException("Super Admin account is disabled")

        # Security check: if unauthenticated caller tries to setup PIN on an account that already has one,
        # require OTP verification via /pin/reset or require authenticated session.
        if current_super_admin is None and super_admin_id is None:
            if super_admin.pin_hash is not None:
                raise UnauthorizedException(
                    "Security PIN is already configured for this account. Please use /pin/reset with OTP verification to reset your PIN, or login first."
                )

        clean_pin = data.pin.strip()
        super_admin.pin_hash = get_password_hash(clean_pin)
        super_admin.pin_set_at = datetime.utcnow()
        self.db.commit()
        self.db.refresh(super_admin)
        self._clear_failed_attempts("pin", super_admin.email)
        if super_admin.phone:
            self._clear_failed_attempts("pin", super_admin.phone)
        return {
            "id": super_admin.id,
            "email": super_admin.email,
            "full_name": super_admin.full_name,
            "phone": super_admin.phone,
            "is_active": super_admin.is_active,
            "is_primary": bool(getattr(super_admin, "is_primary", False)),
            "created_by_id": getattr(super_admin, "created_by_id", None),
            "has_pin": True,
            "created_at": super_admin.created_at,
            "updated_at": super_admin.updated_at,
            "success": True,
            "message": "Security PIN configured successfully",
        }

    def reset_pin(
        self,
        data: SuperAdminPINReset,
    ) -> dict:
        clean_id, _ = self._clean_identifier(data.identifier)
        super_admin = self._find_by_identifier(data.identifier)
        if not super_admin:
            raise NotFoundException("Super Admin not found with this email or mobile number")

        if not super_admin.is_active:
            raise UnauthorizedException("Super Admin account is disabled")

        if not self._verify_otp(clean_id, data.otp, super_admin_id=super_admin.id):
            raise UnauthorizedException("Invalid or expired OTP")

        clean_pin = data.new_pin.strip()
        super_admin.pin_hash = get_password_hash(clean_pin)
        super_admin.pin_set_at = datetime.utcnow()
        self.db.commit()
        self.db.refresh(super_admin)
        self._clear_failed_attempts("pin", super_admin.email)
        if super_admin.phone:
            self._clear_failed_attempts("pin", super_admin.phone)

        return {
            "id": super_admin.id,
            "email": super_admin.email,
            "full_name": super_admin.full_name,
            "phone": super_admin.phone,
            "is_active": super_admin.is_active,
            "is_primary": bool(getattr(super_admin, "is_primary", False)),
            "created_by_id": getattr(super_admin, "created_by_id", None),
            "has_pin": True,
            "created_at": super_admin.created_at,
            "updated_at": super_admin.updated_at,
            "success": True,
            "message": "Security PIN reset successfully",
        }

    def get_by_id(
        self,
        super_admin_id: int,
    ) -> SuperAdmin:
        super_admin = (
            self.db.query(SuperAdmin)
            .filter(
                SuperAdmin.id == super_admin_id
            )
            .first()
        )

        if not super_admin:
            raise NotFoundException(
                "Super Admin not found"
            )

        return super_admin

    def list_super_admins(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        is_active: bool | None = None,
    ) -> dict:
        query = self.db.query(SuperAdmin)

        if is_active is not None:
            query = query.filter(SuperAdmin.is_active.is_(is_active))

        if search:
            clean_search = search.strip()
            if clean_search:
                term = f"%{clean_search}%"
                query = query.filter(
                    or_(
                        SuperAdmin.full_name.ilike(term),
                        SuperAdmin.email.ilike(term),
                        SuperAdmin.phone.ilike(term),
                    )
                )

        total = query.count()
        total_pages = (total + page_size - 1) // page_size if total > 0 else 0

        if total == 0:
            return {
                "items": [],
                "page": page,
                "page_size": page_size,
                "total": 0,
                "total_pages": 0,
            }

        skip = (page - 1) * page_size
        items = (
            query
            .order_by(
                SuperAdmin.created_at.desc(),
                SuperAdmin.id.desc(),
            )
            .offset(skip)
            .limit(page_size)
            .all()
        )

        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        }

    def update_super_admin(
        self,
        super_admin_id: int,
        data: SuperAdminUpdate,
        current_super_admin: Optional[SuperAdmin] = None,
    ) -> SuperAdmin:
        if (
            current_super_admin is not None
            and super_admin_id != current_super_admin.id
            and not getattr(current_super_admin, "is_primary", False)
        ):
            raise ForbiddenException(
                "Only the primary Super Admin can update other Super Admins"
            )

        super_admin = self.get_by_id(
            super_admin_id
        )

        if data.email is not None:
            existing = (
                self.db.query(SuperAdmin)
                .filter(
                    func.lower(SuperAdmin.email)
                    == data.email.lower(),
                    SuperAdmin.id != super_admin_id,
                )
                .first()
            )

            if existing:
                raise ConflictException(
                    "Email already belongs to another Super Admin"
                )

            super_admin.email = data.email

        if data.full_name is not None:
            super_admin.full_name = data.full_name

        if data.phone is not None:
            existing_phone = (
                self.db.query(SuperAdmin)
                .filter(
                    SuperAdmin.phone == data.phone,
                    SuperAdmin.id != super_admin_id,
                )
                .first()
            )
            if existing_phone:
                raise ConflictException(
                    "Phone number already belongs to another Super Admin"
                )
            super_admin.phone = data.phone

        if getattr(data, "password", None):
            super_admin.hashed_password = get_password_hash(data.password)

        if getattr(data, "pin", None):
            clean_pin = data.pin.strip()
            super_admin.pin_hash = get_password_hash(clean_pin)
            super_admin.pin_set_at = datetime.utcnow()

        self.db.commit()
        self.db.refresh(super_admin)

        return super_admin

    def update_profile(
        self,
        super_admin_id: int,
        data: SuperAdminProfileUpdate,
    ) -> SuperAdmin:
        super_admin = self.get_by_id(super_admin_id)

        if data.email is not None and data.email.strip():
            clean_email = data.email.strip().lower()
            existing = (
                self.db.query(SuperAdmin)
                .filter(
                    func.lower(SuperAdmin.email) == clean_email,
                    SuperAdmin.id != super_admin_id,
                )
                .first()
            )
            if existing:
                raise ConflictException("Email already belongs to another Super Admin")
            super_admin.email = clean_email

        if data.full_name is not None and data.full_name.strip():
            super_admin.full_name = data.full_name.strip()

        if data.phone is not None and data.phone.strip():
            super_admin.phone = data.phone.strip()

        # Update password if provided
        if data.password is not None and data.password.strip():
            super_admin.hashed_password = get_password_hash(data.password.strip())

        # Update security PIN if provided
        if data.pin is not None and data.pin.strip():
            clean_pin = data.pin.strip()
            if not clean_pin.isdigit() or len(clean_pin) not in {4, 6}:
                raise AppException("PIN must be 4 or 6 numeric digits")
            super_admin.pin_hash = get_password_hash(clean_pin)
            super_admin.pin_set_at = datetime.utcnow()

        self.db.commit()
        self.db.refresh(super_admin)
        return super_admin

    def update_status(
        self,
        super_admin_id: int,
        is_active: bool,
        current_super_admin: Optional[SuperAdmin] = None,
    ) -> SuperAdmin:
        if current_super_admin is not None:
            if super_admin_id == current_super_admin.id and not is_active:
                raise UnauthorizedException(
                    "You cannot deactivate your own account"
                )
            if not getattr(current_super_admin, "is_primary", False):
                raise ForbiddenException(
                    "Only the primary Super Admin can activate or deactivate Super Admins"
                )

        super_admin = self.get_by_id(
            super_admin_id
        )

        if not is_active:
            if getattr(super_admin, "is_primary", False):
                raise ForbiddenException(
                    "Cannot deactivate the primary Super Admin"
                )

            active_count = (
                self.db.query(SuperAdmin)
                .filter(SuperAdmin.is_active.is_(True))
                .count()
            )
            if active_count <= 1:
                raise ForbiddenException(
                    "Cannot deactivate the only active Super Admin"
                )

        super_admin.is_active = is_active

        self.db.commit()
        self.db.refresh(super_admin)

        return super_admin

    def delete_super_admin(
        self,
        super_admin_id: int,
        current_super_admin_id: int,
        current_super_admin: Optional[SuperAdmin] = None,
    ):
        super_admin = self.get_by_id(
            super_admin_id
        )

        if super_admin.id == current_super_admin_id:
            raise ConflictException(
                "You cannot delete your own Super Admin account"
            )

        if current_super_admin is not None and not getattr(current_super_admin, "is_primary", False):
            raise ForbiddenException(
                "Only the primary Super Admin can delete Super Admins"
            )

        if getattr(super_admin, "is_primary", False):
            raise ForbiddenException(
                "Cannot delete the primary Super Admin"
            )

        active_count = (
            self.db.query(SuperAdmin)
            .filter(SuperAdmin.is_active.is_(True))
            .count()
        )
        if active_count <= 1:
            raise ForbiddenException(
                "Cannot delete the only Super Admin"
            )

        self.db.delete(super_admin)
        self.db.commit()

        return {
            "success": True,
            "message": "Super Admin deleted successfully",
        }

    def transfer_primary(
        self,
        target_super_admin_id: int,
        current_super_admin: SuperAdmin,
    ) -> dict:
        if not getattr(current_super_admin, "is_primary", False):
            raise ForbiddenException(
                "Only the primary Super Admin can transfer primary ownership"
            )

        target = self.get_by_id(target_super_admin_id)

        if target.id == current_super_admin.id:
            raise ConflictException(
                "You are already the primary Super Admin"
            )

        if not target.is_active:
            raise ForbiddenException(
                "Cannot transfer primary role to an inactive Super Admin"
            )

        previous_primary_id = current_super_admin.id
        try:
            self.db.query(SuperAdmin).filter(
                SuperAdmin.is_primary.is_(True)
            ).update({"is_primary": False}, synchronize_session=False)
            target.is_primary = True
            self.db.commit()
            self.db.refresh(target)
        except Exception:
            self.db.rollback()
            raise

        logger.info(
            "Primary Super Admin transferred from id=%s to id=%s (%s)",
            previous_primary_id,
            target.id,
            target.email,
        )

        return {
            "success": True,
            "message": f"Primary Super Admin role transferred to {target.email}",
            "previous_primary_id": previous_primary_id,
            "new_primary": target,
        }

    def change_password(
        self,
        super_admin_id: int,
        data: SuperAdminChangePassword,
    ):
        super_admin = self.get_by_id(
            super_admin_id
        )

        if not verify_password(
            data.current_password,
            super_admin.hashed_password,
        ):
            raise UnauthorizedException(
                "Current password is incorrect"
            )

        if verify_password(
            data.new_password,
            super_admin.hashed_password,
        ):
            raise AppException(
                "New password cannot be the same as the current password"
            )

        super_admin.hashed_password = get_password_hash(
            data.new_password
        )

        self.db.commit()

        return {
            "success": True,
            "message": "Password changed successfully",
        }

    def list_tenants(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        is_active: bool | None = None,
        plan: str | None = None,
        subscription_status: str | None = None,
    ) -> dict:
        query = self.db.query(Tenant)

        if is_active is not None:
            query = query.filter(Tenant.is_active.is_(is_active))

        if plan:
            clean_plan = plan.strip()
            if clean_plan:
                query = query.filter(Tenant.plan == clean_plan)

        if subscription_status:
            clean_status = subscription_status.strip()
            if clean_status:
                query = query.filter(Tenant.subscription_status == clean_status)

        if search:
            clean_search = search.strip()
            if clean_search:
                term = f"%{clean_search}%"
                query = query.filter(
                    or_(
                        Tenant.name.ilike(term),
                        Tenant.domain.ilike(term),
                        Tenant.users.any(User.email.ilike(term)),
                    )
                )

        total = query.count()
        total_pages = (total + page_size - 1) // page_size if total > 0 else 0

        if total == 0:
            return {
                "items": [],
                "page": page,
                "page_size": page_size,
                "total": 0,
                "total_pages": 0,
            }

        skip = (page - 1) * page_size
        items = (
            query
            .options(selectinload(Tenant.users))
            .order_by(Tenant.created_at.desc(), Tenant.id.desc())
            .offset(skip)
            .limit(page_size)
            .all()
        )

        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        }

    def get_tenant(
        self,
        tenant_id: int,
    ) -> dict:
        tenant = (
            self.db.query(Tenant)
            .filter(
                Tenant.id == tenant_id
            )
            .first()
        )

        if not tenant:
            raise NotFoundException(
                "Tenant not found"
            )

        # 1. Store counts via DB-level aggregation
        store_stats = (
            self.db.query(
                func.count(Store.id).label("total"),
                func.coalesce(
                    func.sum(case((Store.is_active.is_(True), 1), else_=0)),
                    0,
                ).label("active"),
            )
            .filter(Store.tenant_id == tenant_id)
            .one()
        )
        total_stores = store_stats.total or 0
        active_stores = int(store_stats.active or 0)

        # 2. User / Staff counts via DB-level aggregation
        user_stats = (
            self.db.query(
                func.count(User.id).label("total"),
                func.coalesce(
                    func.sum(case((User.is_active.is_(True), 1), else_=0)),
                    0,
                ).label("active"),
            )
            .filter(
                User.tenant_id == tenant_id,
                User.is_deleted.is_(False),
            )
            .one()
        )
        total_users = user_stats.total or 0
        active_users = int(user_stats.active or 0)

        # 3. Owner / Admin info
        owner_user = (
            self.db.query(User)
            .join(Role, Role.id == User.role_id)
            .filter(
                User.tenant_id == tenant_id,
                User.is_deleted.is_(False),
                func.lower(Role.name).in_(["admin", "owner"]),
            )
            .order_by(User.id.asc())
            .first()
        )

        if not owner_user:
            owner_user = (
                self.db.query(User)
                .filter(
                    User.tenant_id == tenant_id,
                    User.is_deleted.is_(False),
                )
                .order_by(User.id.asc())
                .first()
            )

        owner_data = None
        if owner_user:
            role_name = owner_user.role.name if owner_user.role else None
            owner_data = {
                "id": owner_user.id,
                "email": owner_user.email,
                "full_name": owner_user.full_name,
                "phone": owner_user.phone,
                "role": role_name,
                "is_active": owner_user.is_active,
                "created_at": owner_user.created_at,
            }

        # 4. Concise store summary list (deterministic ordering, limit 20)
        store_records = (
            self.db.query(Store)
            .filter(Store.tenant_id == tenant_id)
            .order_by(Store.is_main.desc(), Store.id.asc())
            .limit(20)
            .all()
        )

        stores_summary = [
            {
                "id": s.id,
                "name": s.name,
                "code": s.code,
                "city": s.city,
                "state": s.state,
                "is_main": s.is_main,
                "is_active": s.is_active,
                "created_at": s.created_at,
            }
            for s in store_records
        ]

        owner_email = owner_data["email"] if owner_data else None
        owner_phone = owner_data["phone"] if owner_data else None

        return {
            "id": tenant.id,
            "name": tenant.name,
            "business_name": tenant.name,
            "slug": tenant.slug,
            "email": tenant.email or owner_email,
            "phone": tenant.phone or owner_phone,
            "is_active": tenant.is_active,
            "plan": tenant.plan,
            "subscription_status": tenant.subscription_status,
            "subscription_end_date": tenant.subscription_end_date,
            "created_at": tenant.created_at,
            "updated_at": tenant.updated_at,
            "owner": owner_data,
            "total_stores": total_stores,
            "active_stores": active_stores,
            "total_users": total_users,
            "active_users": active_users,
            "stores": stores_summary,
        }

    def create_tenant(
        self,
        data: SuperAdminStoreOwnerCreate,
    ) -> dict:
        business_name = (getattr(data, "business_name", None) or data.store_name or "").strip()
        store_name = (data.store_name or "").strip()
        if not store_name:
            store_name = business_name
        owner_name = (data.owner_name or "").strip()
        owner_email = str(data.owner_email or "").strip().lower()
        owner_phone = data.owner_phone
        domain_val = (data.domain or "").strip().lower()

        if not business_name:
            raise AppException("Business / Company name is required")
        if not owner_name:
            raise AppException("Owner name is required")
        if not owner_email:
            raise AppException("Owner email is required")

        if not domain_val:
            base_slug = re.sub(r"[^a-z0-9]+", "-", business_name.lower()).strip("-")
            domain_val = base_slug or "store"

        domain_val = re.sub(r"[^a-z0-9-]+", "", domain_val).strip("-")
        if not domain_val:
            domain_val = "store"

        candidate_domain = domain_val
        counter = 1
        while self.db.query(Tenant).filter(Tenant.domain == candidate_domain).first():
            candidate_domain = f"{domain_val}-{counter}"
            counter += 1
        domain_val = candidate_domain

        existing_user = (
            self.db.query(User)
            .filter(func.lower(User.email) == owner_email.lower())
            .first()
        )
        if existing_user:
            raise ConflictException("Email address is already registered")

        if owner_phone:
            owner_phone = owner_phone.strip()
            if owner_phone:
                try:
                    owner_phone = normalize_phone_number(owner_phone)
                except ValueError:
                    pass
                existing_phone_user = UserRepository(self.db).get_active_user_by_phone(owner_phone)
                if existing_phone_user:
                    raise ConflictException("Phone number is already registered")

        try:
            settings_dict = {}
            if data.address:
                settings_dict["address"] = data.address
            if data.city:
                settings_dict["city"] = data.city
            if data.state:
                settings_dict["state"] = data.state
            if data.pincode:
                settings_dict["pincode"] = data.pincode
            if owner_phone:
                settings_dict["phone"] = owner_phone
            if owner_email:
                settings_dict["email"] = owner_email

            tenant = Tenant(
                name=business_name,
                domain=domain_val,
                is_active=True,
                settings=settings_dict or None,
            )
            self.db.add(tenant)
            self.db.flush()

            for role_name in UserRole:
                if role_name == UserRole.SUPERADMIN:
                    continue
                role = Role(
                    tenant_id=tenant.id,
                    name=role_name.value,
                    description=DEFAULT_ROLE_DESCRIPTIONS.get(role_name, None),
                    permissions=DEFAULT_ROLE_PERMISSIONS[role_name],
                    is_system=True,
                )
                self.db.add(role)
            self.db.flush()

            admin_role = (
                self.db.query(Role)
                .filter(
                    Role.tenant_id == tenant.id,
                    Role.name == UserRole.ADMIN.value,
                )
                .first()
            )
            if not admin_role:
                self.db.rollback()
                raise AppException("Admin role could not be created")

            main_store = Store(
                tenant_id=tenant.id,
                name=store_name,
                code="MAIN-01",
                address=data.address,
                city=data.city,
                state=data.state,
                pincode=data.pincode,
                phone=owner_phone,
                email=owner_email,
                is_main=True,
                is_active=True,
            )
            self.db.add(main_store)
            self.db.flush()

            user = User(
                tenant_id=tenant.id,
                role_id=admin_role.id,
                store_id=None,
                email=owner_email,
                password_hash=get_password_hash(data.password),
                full_name=owner_name,
                phone=owner_phone,
                is_active=True,
            )
            self.db.add(user)
            self.db.flush()

            SaaSSubscriptionService(self.db).create_initial_subscription(
                tenant_id=tenant.id,
                plan_id=getattr(data, "plan_id", None),
                plan_code=data.plan_code,
            )

            if getattr(data, "seed_default_categories", True):
                raw_templates = getattr(data, "category_templates", None) or [CategoryTemplateType.ALL]
                templates = [
                    tpl if isinstance(tpl, CategoryTemplateType) else CategoryTemplateType(tpl)
                    for tpl in raw_templates
                ]
                CategoryService(self.db).seed_default_categories(
                    tenant_id=tenant.id,
                    templates=templates,
                    include_subcategories=True,
                    is_active=True,
                    commit=False,
                )

            self.db.commit()
            return self.get_tenant(tenant.id)
        except ConflictException:
            self.db.rollback()
            raise
        except IntegrityError as exc:
            self.db.rollback()
            if "uq_users_active_phone" in str(exc) or "active_phone" in str(exc).lower():
                raise ConflictException("Phone number is already registered") from exc
            raise ConflictException("Tenant or user information already exists") from exc
        except Exception:
            self.db.rollback()
            raise

    def update_tenant(
        self,
        tenant_id: int,
        data: SuperAdminStoreOwnerUpdate,
    ) -> dict:
        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")

        business_name = getattr(data, "business_name", None)
        if business_name is not None and business_name.strip():
            tenant.name = business_name.strip()
        elif data.store_name is not None and data.store_name.strip():
            tenant.name = data.store_name.strip()

        if data.store_name is not None and data.store_name.strip():
            main_store = (
                self.db.query(Store)
                .filter(Store.tenant_id == tenant_id, Store.is_main.is_(True))
                .first()
            )
            if main_store:
                main_store.name = data.store_name.strip()

        if getattr(data, "is_active", None) is not None:
            tenant.is_active = data.is_active

        settings = dict(tenant.settings or {})
        if data.address is not None:
            settings["address"] = data.address
        if data.city is not None:
            settings["city"] = data.city
        if data.state is not None:
            settings["state"] = data.state
        if data.pincode is not None:
            settings["pincode"] = data.pincode
        owner_phone = data.owner_phone
        if owner_phone is not None:
            settings["phone"] = owner_phone
        tenant.settings = settings

        owner_name = data.owner_name
        if owner_name is not None or owner_phone is not None:
            owner_user = (
                self.db.query(User)
                .join(Role, Role.id == User.role_id)
                .filter(
                    User.tenant_id == tenant_id,
                    User.is_deleted.is_(False),
                    func.lower(Role.name).in_(["admin", "owner"]),
                )
                .order_by(User.id.asc())
                .first()
            )
            if owner_user:
                if owner_name is not None:
                    owner_user.full_name = owner_name.strip()
                if owner_phone is not None:
                    cleaned_phone = owner_phone.strip() if owner_phone else ""
                    if cleaned_phone:
                        try:
                            norm_phone = normalize_phone_number(cleaned_phone)
                        except ValueError:
                            norm_phone = cleaned_phone
                        if norm_phone != owner_user.phone:
                            existing_phone_user = UserRepository(self.db).get_active_user_by_phone(norm_phone)
                            if existing_phone_user and existing_phone_user.id != owner_user.id:
                                raise ConflictException("Phone number is already in use")
                        owner_user.phone = norm_phone
                    else:
                        owner_user.phone = None

        try:
            self.db.commit()
            return self.get_tenant(tenant.id)
        except IntegrityError as exc:
            self.db.rollback()
            if "uq_users_active_phone" in str(exc) or "active_phone" in str(exc).lower():
                raise ConflictException("Phone number is already in use") from exc
            raise ConflictException("Tenant update conflict") from exc

    def delete_tenant(
        self,
        tenant_id: int,
    ) -> dict:
        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")

        tenant.is_active = False

        stores = self.db.query(Store).filter(Store.tenant_id == tenant_id).all()
        for s in stores:
            s.is_active = False

        users = self.db.query(User).filter(User.tenant_id == tenant_id).all()
        for u in users:
            u.is_active = False
            u.is_deleted = True

        # Cancel any active/trialing/past_due SaaS subscriptions to stop recurring billing
        active_subs = (
            self.db.query(SaaSSubscription)
            .filter(
                SaaSSubscription.tenant_id == tenant_id,
                SaaSSubscription.status.in_(["trialing", "active", "past_due"]),
            )
            .all()
        )
        now = datetime.utcnow()
        for sub in active_subs:
            sub.status = "cancelled"
            sub.cancelled_at = now
            sub.cancel_at_period_end = True

        tenant.subscription_status = "cancelled"

        self.db.commit()
        return {
            "success": True,
            "message": f"Store Owner (Tenant {tenant_id}) deleted/deactivated successfully",
        }

    def update_tenant_status(
        self,
        tenant_id: int,
        is_active: bool,
    ) -> Tenant:
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .first()
        )

        if not tenant:
            raise NotFoundException("Tenant not found")

        tenant.is_active = is_active

        self.db.commit()
        self.db.refresh(tenant)

        return tenant

    def list_tenant_users(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        role: str | None = None,
        is_active: bool | None = None,
    ) -> dict:
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .first()
        )

        if not tenant:
            raise NotFoundException("Tenant not found")

        query = (
            self.db.query(User)
            .filter(
                User.tenant_id == tenant_id,
                User.is_deleted.is_(False),
            )
        )

        if is_active is not None:
            query = query.filter(User.is_active.is_(is_active))

        if role:
            clean_role = role.strip()
            if clean_role:
                query = query.join(Role, Role.id == User.role_id).filter(
                    func.lower(Role.name) == clean_role.lower()
                )

        if search:
            clean_search = search.strip()
            if clean_search:
                term = f"%{clean_search}%"
                query = query.filter(
                    or_(
                        User.full_name.ilike(term),
                        User.email.ilike(term),
                        User.phone.ilike(term),
                    )
                )

        total = query.count()
        total_pages = (total + page_size - 1) // page_size if total > 0 else 0

        if total == 0:
            return {
                "items": [],
                "page": page,
                "page_size": page_size,
                "total": 0,
                "total_pages": 0,
            }

        skip = (page - 1) * page_size
        items = (
            query
            .options(joinedload(User.role))
            .order_by(User.created_at.desc(), User.id.desc())
            .offset(skip)
            .limit(page_size)
            .all()
        )

        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        }

    def list_tenant_stores(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        is_active: bool | None = None,
        is_main: bool | None = None,
        city: str | None = None,
        state: str | None = None,
    ) -> dict:
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .first()
        )

        if not tenant:
            raise NotFoundException("Tenant not found")

        query = self.db.query(Store).filter(Store.tenant_id == tenant_id)

        if is_active is not None:
            query = query.filter(Store.is_active.is_(is_active))

        if is_main is not None:
            query = query.filter(Store.is_main.is_(is_main))

        if city:
            clean_city = city.strip()
            if clean_city:
                query = query.filter(func.lower(Store.city) == clean_city.lower())

        if state:
            clean_state = state.strip()
            if clean_state:
                query = query.filter(func.lower(Store.state) == clean_state.lower())

        if search:
            clean_search = search.strip()
            if clean_search:
                term = f"%{clean_search}%"
                query = query.filter(
                    or_(
                        Store.name.ilike(term),
                        Store.code.ilike(term),
                        Store.city.ilike(term),
                        Store.phone.ilike(term),
                        Store.email.ilike(term),
                    )
                )

        total = query.count()
        total_pages = (total + page_size - 1) // page_size if total > 0 else 0

        if total == 0:
            return {
                "items": [],
                "page": page,
                "page_size": page_size,
                "total": 0,
                "total_pages": 0,
            }

        skip = (page - 1) * page_size
        items = (
            query
            .order_by(Store.created_at.desc(), Store.id.desc())
            .offset(skip)
            .limit(page_size)
            .all()
        )

        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        }

    def dashboard(self):
        total_super_admins = (
            self.db.query(SuperAdmin)
            .count()
        )

        active_super_admins = (
            self.db.query(SuperAdmin)
            .filter(
                SuperAdmin.is_active.is_(True)
            )
            .count()
        )

        inactive_super_admins = (
            self.db.query(SuperAdmin)
            .filter(
                SuperAdmin.is_active.is_(False)
            )
            .count()
        )

        total_tenants = (
            self.db.query(Tenant)
            .count()
        )

        total_users = (
            self.db.query(User)
            .count()
        )

        active_tenants = 0
        inactive_tenants = 0

        if hasattr(Tenant, "is_active"):
            active_tenants = (
                self.db.query(Tenant)
                .filter(
                    Tenant.is_active.is_(True)
                )
                .count()
            )

            inactive_tenants = (
                self.db.query(Tenant)
                .filter(
                    Tenant.is_active.is_(False)
                )
                .count()
            )

        # Subscription status breakdown
        valid_statuses = ["trialing", "active", "past_due", "expired", "cancelled"]
        subscriptions_by_status = {st: 0 for st in valid_statuses}
        status_counts = (
            self.db.query(SaaSSubscription.status, func.count(SaaSSubscription.id))
            .group_by(SaaSSubscription.status)
            .all()
        )
        for st, count in status_counts:
            subscriptions_by_status[st] = count

        expired_subscriptions_count = subscriptions_by_status.get("expired", 0)

        pending_upgrades_count = (
            self.db.query(SaaSSubscription)
            .filter(SaaSSubscription.pending_plan_id.isnot(None))
            .count()
        )

        scheduled_downgrades_count = (
            self.db.query(SaaSSubscription)
            .filter(SaaSSubscription.scheduled_plan_id.isnot(None))
            .count()
        )

        # Cumulative paid SaaS invoice revenue
        total_rev = (
            self.db.query(func.coalesce(func.sum(SaaSInvoice.total_amount), 0))
            .filter(SaaSInvoice.status == "paid")
            .scalar()
        )
        total_saas_revenue = Decimal(str(total_rev)) if total_rev is not None else Decimal("0.00")

        # Calculate MRR & ARR from active subscriptions
        active_subs_list = (
            self.db.query(SaaSSubscription)
            .options(joinedload(SaaSSubscription.plan))
            .filter(SaaSSubscription.status == "active")
            .all()
        )
        mrr_sum = Decimal("0.00")
        for sub in active_subs_list:
            interval = (sub.billing_interval or (sub.plan.billing_interval if sub.plan else "monthly")).lower()
            unit_p = sub.unit_price if sub.unit_price is not None else (
                sub.plan.price if sub.plan else Decimal("0.00")
            )
            if interval in ["annual", "yearly"]:
                mrr_sum += (Decimal(str(unit_p)) / Decimal("12.0"))
            else:
                mrr_sum += Decimal(str(unit_p))

        monthly_recurring_revenue = mrr_sum.quantize(Decimal("0.01"))
        annual_recurring_revenue = (monthly_recurring_revenue * Decimal("12.0")).quantize(Decimal("0.01"))

        total_stores = self.db.query(Store).count()
        active_stores = self.db.query(Store).filter(Store.is_active.is_(True)).count()
        active_plans = self.db.query(SaaSPlan).filter(SaaSPlan.is_active.is_(True)).count()

        pending_upi_transactions = self.db.query(SaaSUPITransaction).filter(SaaSUPITransaction.status.in_(["pending", "submitted"])).count()
        verified_upi_transactions = self.db.query(SaaSUPITransaction).filter(SaaSUPITransaction.status == "verified").count()
        rejected_upi_transactions = self.db.query(SaaSUPITransaction).filter(SaaSUPITransaction.status == "rejected").count()

        return {
            "total_super_admins": total_super_admins,
            "active_super_admins": active_super_admins,
            "inactive_super_admins": inactive_super_admins,
            "total_tenants": total_tenants,
            "active_tenants": active_tenants,
            "inactive_tenants": inactive_tenants,
            "total_users": total_users,
            "total_stores": total_stores,
            "active_stores": active_stores,
            "active_plans": active_plans,
            "pending_upi_transactions": pending_upi_transactions,
            "verified_upi_transactions": verified_upi_transactions,
            "rejected_upi_transactions": rejected_upi_transactions,
            "subscriptions_by_status": subscriptions_by_status,
            "expired_subscriptions_count": expired_subscriptions_count,
            "pending_upgrades_count": pending_upgrades_count,
            "scheduled_downgrades_count": scheduled_downgrades_count,
            "total_saas_revenue": total_saas_revenue,
            "monthly_recurring_revenue": monthly_recurring_revenue,
            "annual_recurring_revenue": annual_recurring_revenue,
        }

    # =========================
    # SAAS PLAN CATALOG CRUD
    # =========================

    def create_plan(
        self,
        data: SaaSPlanCreate,
    ) -> SaaSPlan:
        code_norm = data.code.strip().lower()

        existing = (
            self.db.query(SaaSPlan)
            .filter(
                func.lower(SaaSPlan.code) == code_norm
            )
            .first()
        )

        if existing:
            raise ConflictException(
                f"Plan with code '{data.code}' already exists"
            )

        plan = SaaSPlan(
            name=data.name.strip(),
            code=code_norm,
            description=data.description.strip() if data.description is not None else None,
            price=data.price,
            currency=data.currency,
            billing_interval=data.billing_interval,
            trial_days=data.trial_days,
            is_active=data.is_active,
        )

        try:
            self.db.add(plan)
            self.db.commit()
            self.db.refresh(plan)
        except IntegrityError:
            self.db.rollback()
            raise ConflictException(
                f"Plan with code '{data.code}' already exists"
            )

        return plan

    def list_plans(
        self,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        is_active: bool | None = None,
    ) -> dict:
        query = self.db.query(SaaSPlan)

        if is_active is not None:
            query = query.filter(
                SaaSPlan.is_active.is_(is_active)
            )

        if search:
            search_term = f"%{search.strip()}%"
            query = query.filter(
                or_(
                    SaaSPlan.name.ilike(search_term),
                    SaaSPlan.code.ilike(search_term),
                )
            )

        total = query.count()
        total_pages = math.ceil(total / page_size) if total > 0 else 0
        skip = (page - 1) * page_size

        items = (
            query
            .order_by(
                SaaSPlan.created_at.desc(),
                SaaSPlan.id.desc(),
            )
            .offset(skip)
            .limit(page_size)
            .all()
        )

        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        }

    def get_plan(
        self,
        plan_id: int,
    ) -> SaaSPlan:
        plan = (
            self.db.query(SaaSPlan)
            .filter(SaaSPlan.id == plan_id)
            .first()
        )

        if not plan:
            raise NotFoundException(
                "SaaS Plan not found"
            )

        return plan

    def update_plan(
        self,
        plan_id: int,
        data: SaaSPlanUpdate,
    ) -> SaaSPlan:
        plan = self.get_plan(plan_id)

        update_dict = data.model_dump(
            exclude_unset=True
        )

        # Protect immutable and system managed fields
        update_dict.pop("id", None)
        update_dict.pop("code", None)
        update_dict.pop("created_at", None)
        update_dict.pop("updated_at", None)

        for key, value in update_dict.items():
            if key == "description" and value is not None:
                value = value.strip()
            elif key == "name" and value is not None:
                value = value.strip()
            setattr(plan, key, value)

        self.db.commit()
        self.db.refresh(plan)

        return plan

    def activate_plan(
        self,
        plan_id: int,
    ) -> SaaSPlan:
        plan = self.get_plan(plan_id)
        plan.is_active = True
        self.db.commit()
        self.db.refresh(plan)
        return plan

    def deactivate_plan(
        self,
        plan_id: int,
    ) -> SaaSPlan:
        plan = self.get_plan(plan_id)
        if plan.code.lower() == "basic":
            raise AppException("The default 'basic' plan cannot be deactivated")
        plan.is_active = False
        self.db.commit()
        self.db.refresh(plan)
        return plan

    def update_plan_status(
        self,
        plan_id: int,
        is_active: bool,
    ) -> SaaSPlan:
        return self.activate_plan(plan_id) if is_active else self.deactivate_plan(plan_id)

    # =========================
    # SAAS PLAN ENTITLEMENTS
    # =========================

    def list_plan_entitlements(
        self,
        plan_id: int,
    ) -> dict:
        plan = self.get_plan(plan_id)
        items = (
            self.db.query(SaaSPlanEntitlement)
            .filter(SaaSPlanEntitlement.plan_id == plan.id)
            .order_by(SaaSPlanEntitlement.id.asc())
            .all()
        )
        return {
            "plan_id": plan.id,
            "items": items,
            "total": len(items),
        }

    def create_plan_entitlement(
        self,
        plan_id: int,
        data: SaaSPlanEntitlementCreate,
    ) -> SaaSPlanEntitlement:
        plan = self.get_plan(plan_id)
        dim = data.dimension.strip().lower()

        if dim not in EntitlementDimension.ALL:
            raise AppException(
                f"Invalid entitlement dimension '{data.dimension}'. Allowed: {sorted(list(EntitlementDimension.ALL))}"
            )

        existing = (
            self.db.query(SaaSPlanEntitlement)
            .filter(
                SaaSPlanEntitlement.plan_id == plan.id,
                SaaSPlanEntitlement.dimension == dim,
            )
            .first()
        )
        if existing:
            raise ConflictException(
                f"Entitlement for dimension '{dim}' already exists on plan {plan.id}"
            )

        if data.is_unlimited:
            val = None
        else:
            if data.value is None or data.value < 0:
                raise AppException("Limited entitlement must specify a non-negative value")
            val = data.value

        entitlement = SaaSPlanEntitlement(
            plan_id=plan.id,
            dimension=dim,
            value=val,
            is_unlimited=data.is_unlimited,
        )

        try:
            self.db.add(entitlement)
            self.db.flush()
            self.db.commit()
            self.db.refresh(entitlement)
            return entitlement
        except IntegrityError:
            self.db.rollback()
            raise ConflictException(
                f"Entitlement for dimension '{dim}' already exists on plan {plan.id}"
            )

    def update_plan_entitlement(
        self,
        plan_id: int,
        dimension: str,
        data: SaaSPlanEntitlementUpdate,
    ) -> SaaSPlanEntitlement:
        plan = self.get_plan(plan_id)
        dim = dimension.strip().lower()

        if dim not in EntitlementDimension.ALL:
            raise AppException(
                f"Invalid entitlement dimension '{dimension}'. Allowed: {sorted(list(EntitlementDimension.ALL))}"
            )

        entitlement = (
            self.db.query(SaaSPlanEntitlement)
            .filter(
                SaaSPlanEntitlement.plan_id == plan.id,
                SaaSPlanEntitlement.dimension == dim,
            )
            .first()
        )
        if not entitlement:
            raise NotFoundException(
                f"Entitlement for dimension '{dim}' not found on plan {plan.id}"
            )

        if data.is_unlimited:
            entitlement.is_unlimited = True
            entitlement.value = None
        else:
            if data.value is None or data.value < 0:
                raise AppException("Limited entitlement must specify a non-negative value")
            entitlement.is_unlimited = False
            entitlement.value = data.value

        try:
            self.db.flush()
            self.db.commit()
            self.db.refresh(entitlement)
            return entitlement
        except Exception:
            self.db.rollback()
            raise

    def delete_plan_entitlement(
        self,
        plan_id: int,
        dimension: str,
    ) -> None:
        plan = self.get_plan(plan_id)
        dim = dimension.strip().lower()

        entitlement = (
            self.db.query(SaaSPlanEntitlement)
            .filter(
                SaaSPlanEntitlement.plan_id == plan.id,
                SaaSPlanEntitlement.dimension == dim,
            )
            .first()
        )
        if not entitlement:
            raise NotFoundException(
                f"Entitlement for dimension '{dim}' not found on plan {plan.id}"
            )

        try:
            self.db.delete(entitlement)
            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def configure_plan_limits(
        self,
        plan_identifier: int | str | None,
        data: PlanLimitsConfigureRequest,
    ) -> PlanLimitsConfigureResponse:
        """
        Configure all limits (users, stores, products, monthly_orders, etc.)
        for a plan in a single API call (bulk create/update).
        """
        target = plan_identifier
        if target is None:
            raise AppException("plan_id must be provided in URL path")

        plan = None
        if isinstance(target, int) or (isinstance(target, str) and target.isdigit()):
            plan = self.db.query(SaaSPlan).filter(SaaSPlan.id == int(target)).first()
        elif isinstance(target, str):
            plan = (
                self.db.query(SaaSPlan)
                .filter(func.lower(SaaSPlan.code) == target.strip().lower())
                .first()
            )

        if not plan:
            raise NotFoundException(f"SaaS Plan '{target}' not found")

        dim_map: dict[str, tuple[Optional[int], bool]] = {}

        def process_dim(dim_name: str, val: Optional[int], is_unl: Optional[bool]):
            if is_unl is True:
                dim_map[dim_name] = (None, True)
            elif is_unl is False:
                if val is None:
                    raise AppException(f"Dimension '{dim_name}' has is_unlimited=False but no value was provided")
                dim_map[dim_name] = (val, False)
            elif val is not None:
                dim_map[dim_name] = (val, False)
            elif dim_name in data.model_fields_set:
                dim_map[dim_name] = (None, True)

        process_dim("users", data.users, data.is_users_unlimited)
        process_dim("stores", data.stores, data.is_stores_unlimited)
        process_dim("products", data.products, data.is_products_unlimited)
        process_dim("monthly_orders", data.monthly_orders, data.is_monthly_orders_unlimited)

        if not dim_map:
            raise AppException("No limits or dimensions were specified to configure")

        try:
            for dim, (val, is_unl) in dim_map.items():
                entitlement = (
                    self.db.query(SaaSPlanEntitlement)
                    .filter(
                        SaaSPlanEntitlement.plan_id == plan.id,
                        SaaSPlanEntitlement.dimension == dim,
                    )
                    .first()
                )
                if entitlement:
                    entitlement.value = val
                    entitlement.is_unlimited = is_unl
                    entitlement.updated_at = datetime.utcnow()
                else:
                    entitlement = SaaSPlanEntitlement(
                        plan_id=plan.id,
                        dimension=dim,
                        value=val,
                        is_unlimited=is_unl,
                    )
                    self.db.add(entitlement)

            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        current_ents = (
            self.db.query(SaaSPlanEntitlement)
            .filter(SaaSPlanEntitlement.plan_id == plan.id)
            .order_by(SaaSPlanEntitlement.id.asc())
            .all()
        )

        return PlanLimitsConfigureResponse(
            success=True,
            message=f"Limits configured successfully for plan '{plan.name}' (ID: {plan.id})",
            plan_id=plan.id,
            plan_name=plan.name,
            plan_code=plan.code,
            limits=[
                LimitItemDetail(
                    dimension=e.dimension,
                    value=e.value,
                    is_unlimited=e.is_unlimited,
                )
                for e in current_ents
            ],
        )

    # ==========================================
    # P2 TASK 10: SAAS SUBSCRIPTION & BILLING OVERSIGHT
    # ==========================================

    def list_subscriptions(
        self,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
        plan_id: int | None = None,
        tenant_id: int | None = None,
        has_pending_plan: bool | None = None,
        has_scheduled_plan: bool | None = None,
    ) -> dict:
        valid_statuses = {"trialing", "active", "past_due", "cancelled", "expired"}
        if status:
            norm_status = status.strip().lower()
            if norm_status not in valid_statuses:
                raise AppException(
                    detail=f"Invalid subscription status: '{status}'. Must be one of: {', '.join(sorted(valid_statuses))}",
                    status_code=400,
                )

        query = (
            self.db.query(SaaSSubscription)
            .options(
                joinedload(SaaSSubscription.tenant),
                joinedload(SaaSSubscription.plan),
                joinedload(SaaSSubscription.pending_plan),
                joinedload(SaaSSubscription.scheduled_plan),
            )
        )

        if status:
            query = query.filter(SaaSSubscription.status == status.strip().lower())
        if plan_id is not None:
            query = query.filter(SaaSSubscription.plan_id == plan_id)
        if tenant_id is not None:
            query = query.filter(SaaSSubscription.tenant_id == tenant_id)
        if has_pending_plan is True:
            query = query.filter(SaaSSubscription.pending_plan_id.isnot(None))
        elif has_pending_plan is False:
            query = query.filter(SaaSSubscription.pending_plan_id.is_(None))
        if has_scheduled_plan is True:
            query = query.filter(SaaSSubscription.scheduled_plan_id.isnot(None))
        elif has_scheduled_plan is False:
            query = query.filter(SaaSSubscription.scheduled_plan_id.is_(None))

        total = query.count()
        total_pages = math.ceil(total / page_size) if total > 0 else 0

        subscriptions = (
            query.order_by(
                SaaSSubscription.created_at.desc(),
                SaaSSubscription.id.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        items = []
        for sub in subscriptions:
            tenant_name = sub.tenant.name if sub.tenant else ""
            tenant_domain = sub.tenant.domain if sub.tenant else None

            current_plan = (
                SuperAdminPlanSummary(
                    id=sub.plan.id,
                    code=sub.plan.code,
                    name=sub.plan.name,
                    price=sub.plan.price,
                    currency=sub.plan.currency,
                    billing_interval=sub.plan.billing_interval,
                )
                if sub.plan
                else None
            )

            pending_plan = (
                SuperAdminPlanSummary(
                    id=sub.pending_plan.id,
                    code=sub.pending_plan.code,
                    name=sub.pending_plan.name,
                    price=sub.pending_plan.price,
                    currency=sub.pending_plan.currency,
                    billing_interval=sub.pending_plan.billing_interval,
                )
                if sub.pending_plan
                else None
            )

            scheduled_plan = (
                SuperAdminPlanSummary(
                    id=sub.scheduled_plan.id,
                    code=sub.scheduled_plan.code,
                    name=sub.scheduled_plan.name,
                    price=sub.scheduled_plan.price,
                    currency=sub.scheduled_plan.currency,
                    billing_interval=sub.scheduled_plan.billing_interval,
                )
                if sub.scheduled_plan
                else None
            )

            items.append(
                SuperAdminSubscriptionListItem(
                    subscription_id=sub.id,
                    tenant_id=sub.tenant_id,
                    tenant_name=tenant_name,
                    tenant_domain=tenant_domain,
                    status=sub.status,
                    current_plan=current_plan,
                    pending_plan=pending_plan,
                    scheduled_plan=scheduled_plan,
                    unit_price=sub.unit_price,
                    currency=sub.currency,
                    billing_interval=sub.billing_interval,
                    start_date=sub.start_date,
                    current_period_start=sub.current_period_start,
                    current_period_end=sub.current_period_end,
                    trial_end_date=sub.trial_end_date,
                    cancel_at_period_end=sub.cancel_at_period_end,
                    cancelled_at=sub.cancelled_at,
                )
            )

        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        }

    def get_tenant_subscription(self, tenant_id: int) -> dict:
        tenant = (
            self.db.query(Tenant)
            .filter(Tenant.id == tenant_id)
            .first()
        )
        if not tenant:
            raise NotFoundException(f"Tenant {tenant_id} not found")

        if not tenant.current_subscription_id:
            return {
                "tenant_id": tenant.id,
                "tenant_name": tenant.name,
                "tenant_domain": tenant.domain,
                "has_subscription": False,
                "subscription": None,
                "current_plan": None,
                "pending_plan": None,
                "scheduled_plan": None,
                "usage_summary": [],
                "recent_invoices": [],
                "latest_unpaid_invoice": None,
            }

        sub = (
            self.db.query(SaaSSubscription)
            .options(
                joinedload(SaaSSubscription.plan),
                joinedload(SaaSSubscription.pending_plan),
                joinedload(SaaSSubscription.scheduled_plan),
            )
            .filter(SaaSSubscription.id == tenant.current_subscription_id)
            .first()
        )

        if not sub:
            return {
                "tenant_id": tenant.id,
                "tenant_name": tenant.name,
                "tenant_domain": tenant.domain,
                "has_subscription": False,
                "subscription": None,
                "current_plan": None,
                "pending_plan": None,
                "scheduled_plan": None,
                "usage_summary": [],
                "recent_invoices": [],
                "latest_unpaid_invoice": None,
            }

        if sub.tenant_id != tenant.id:
            raise ConflictException(
                detail=f"Subscription {sub.id} does not belong to tenant {tenant.id}"
            )

        entitlement_svc = SaaSEntitlementService(self.db)
        usage_summary = []
        for dim in ["stores", "users", "products"]:
            usage = entitlement_svc.get_usage(tenant.id, dim)
            try:
                limit, is_unlimited = entitlement_svc.get_limit(tenant.id, dim)
            except Exception:
                limit, is_unlimited = None, False
            usage_summary.append(
                SuperAdminEntitlementUsage(
                    dimension=dim,
                    current_usage=usage,
                    limit=limit,
                    is_unlimited=is_unlimited,
                )
            )

        recent_invoices_models = (
            self.db.query(SaaSInvoice)
            .filter(SaaSInvoice.tenant_id == tenant.id)
            .order_by(SaaSInvoice.created_at.desc(), SaaSInvoice.id.desc())
            .limit(5)
            .all()
        )
        recent_invoices = [
            SaaSInvoiceResponse.model_validate(inv) for inv in recent_invoices_models
        ]

        latest_unpaid_model = (
            self.db.query(SaaSInvoice)
            .filter(
                SaaSInvoice.tenant_id == tenant.id,
                SaaSInvoice.status == "unpaid",
            )
            .order_by(SaaSInvoice.created_at.desc(), SaaSInvoice.id.desc())
            .first()
        )
        latest_unpaid_invoice = (
            SaaSInvoiceResponse.model_validate(latest_unpaid_model)
            if latest_unpaid_model
            else None
        )

        current_plan = (
            SuperAdminPlanSummary(
                id=sub.plan.id,
                code=sub.plan.code,
                name=sub.plan.name,
                price=sub.plan.price,
                currency=sub.plan.currency,
                billing_interval=sub.plan.billing_interval,
            )
            if sub.plan
            else None
        )

        pending_plan = (
            SuperAdminPlanSummary(
                id=sub.pending_plan.id,
                code=sub.pending_plan.code,
                name=sub.pending_plan.name,
                price=sub.pending_plan.price,
                currency=sub.pending_plan.currency,
                billing_interval=sub.pending_plan.billing_interval,
            )
            if sub.pending_plan
            else None
        )

        scheduled_plan = (
            SuperAdminPlanSummary(
                id=sub.scheduled_plan.id,
                code=sub.scheduled_plan.code,
                name=sub.scheduled_plan.name,
                price=sub.scheduled_plan.price,
                currency=sub.scheduled_plan.currency,
                billing_interval=sub.scheduled_plan.billing_interval,
            )
            if sub.scheduled_plan
            else None
        )

        sub_info = SuperAdminSubscriptionDetailInfo(
            id=sub.id,
            status=sub.status,
            billing_interval=sub.billing_interval,
            unit_price=sub.unit_price,
            currency=sub.currency,
            start_date=sub.start_date,
            current_period_start=sub.current_period_start,
            current_period_end=sub.current_period_end,
            trial_end_date=sub.trial_end_date,
            cancel_at_period_end=sub.cancel_at_period_end,
            cancelled_at=sub.cancelled_at,
            created_at=sub.created_at,
            updated_at=sub.updated_at,
        )

        return {
            "tenant_id": tenant.id,
            "tenant_name": tenant.name,
            "tenant_domain": tenant.domain,
            "has_subscription": True,
            "subscription": sub_info,
            "current_plan": current_plan,
            "pending_plan": pending_plan,
            "scheduled_plan": scheduled_plan,
            "usage_summary": usage_summary,
            "recent_invoices": recent_invoices,
            "latest_unpaid_invoice": latest_unpaid_invoice,
        }

    def list_invoices(
        self,
        page: int = 1,
        page_size: int = 20,
        status: str | None = None,
        billing_reason: str | None = None,
        tenant_id: int | None = None,
        search: str | None = None,
    ) -> dict:
        valid_statuses = {"unpaid", "paid", "cancelled"}
        if status:
            norm_status = status.strip().lower()
            if norm_status not in valid_statuses:
                raise AppException(
                    detail=f"Invalid invoice status: '{status}'. Must be one of: {', '.join(sorted(valid_statuses))}",
                    status_code=400,
                )

        valid_reasons = {
            "trial_conversion",
            "subscription_cycle",
            "plan_upgrade",
            "manual_renewal",
            "offline_payment",
            "promotional",
            "enterprise_deal",
        }
        if billing_reason:
            norm_reason = billing_reason.strip().lower()
            if norm_reason not in valid_reasons:
                raise AppException(
                    detail=f"Invalid billing reason: '{billing_reason}'. Must be one of: {', '.join(sorted(valid_reasons))}",
                    status_code=400,
                )

        query = self.db.query(SaaSInvoice).options(joinedload(SaaSInvoice.tenant))

        if status:
            query = query.filter(SaaSInvoice.status == status.strip().lower())
        if billing_reason:
            query = query.filter(SaaSInvoice.billing_reason == billing_reason.strip().lower())
        if tenant_id is not None:
            query = query.filter(SaaSInvoice.tenant_id == tenant_id)
        if search:
            query = query.filter(
                func.lower(SaaSInvoice.invoice_number).like(f"%{search.strip().lower()}%")
            )

        total = query.count()
        total_pages = math.ceil(total / page_size) if total > 0 else 0

        invoices = (
            query.order_by(
                SaaSInvoice.created_at.desc(),
                SaaSInvoice.id.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        items = []
        for inv in invoices:
            tenant_name = inv.tenant.name if inv.tenant else ""
            items.append(
                SuperAdminInvoiceListItem(
                    invoice_id=inv.id,
                    invoice_number=inv.invoice_number,
                    tenant_id=inv.tenant_id,
                    tenant_name=tenant_name,
                    subscription_id=inv.subscription_id,
                    billing_reason=inv.billing_reason,
                    subtotal=inv.subtotal,
                    tax_amount=inv.tax_amount,
                    total_amount=inv.total_amount,
                    currency=inv.currency,
                    status=inv.status,
                    due_date=inv.due_date,
                    paid_at=inv.paid_at,
                    created_at=inv.created_at,
                )
            )

        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        }

    def get_invoice(self, invoice_id: int) -> dict:
        invoice = (
            self.db.query(SaaSInvoice)
            .options(
                joinedload(SaaSInvoice.tenant),
                joinedload(SaaSInvoice.subscription).joinedload(SaaSSubscription.plan),
            )
            .filter(SaaSInvoice.id == invoice_id)
            .first()
        )
        if not invoice:
            raise NotFoundException(f"Invoice {invoice_id} not found")

        tenant_resp = (
            SuperAdminTenantSummary(
                id=invoice.tenant.id,
                name=invoice.tenant.name,
                domain=invoice.tenant.domain,
                is_active=invoice.tenant.is_active,
            )
            if invoice.tenant
            else None
        )

        sub = invoice.subscription
        sub_resp = None
        current_plan_resp = None
        if sub:
            sub_resp = SuperAdminSubscriptionDetailInfo(
                id=sub.id,
                status=sub.status,
                billing_interval=sub.billing_interval,
                unit_price=sub.unit_price,
                currency=sub.currency,
                start_date=sub.start_date,
                current_period_start=sub.current_period_start,
                current_period_end=sub.current_period_end,
                trial_end_date=sub.trial_end_date,
                cancel_at_period_end=sub.cancel_at_period_end,
                cancelled_at=sub.cancelled_at,
                created_at=sub.created_at,
                updated_at=sub.updated_at,
            )
            if sub.plan:
                current_plan_resp = SuperAdminPlanSummary(
                    id=sub.plan.id,
                    code=sub.plan.code,
                    name=sub.plan.name,
                    price=sub.plan.price,
                    currency=sub.plan.currency,
                    billing_interval=sub.plan.billing_interval,
                )

        upi_transactions_models = (
            self.db.query(SaaSUPITransaction)
            .filter(SaaSUPITransaction.invoice_id == invoice.id)
            .order_by(
                SaaSUPITransaction.created_at.desc(),
                SaaSUPITransaction.id.desc(),
            )
            .all()
        )
        upi_transactions = [
            UPITransactionResponse.model_validate(tx) for tx in upi_transactions_models
        ]
        latest_upi_transaction = upi_transactions[0] if upi_transactions else None

        return {
            "invoice": SaaSInvoiceResponse.model_validate(invoice),
            "tenant": tenant_resp,
            "subscription": sub_resp,
            "current_plan": current_plan_resp,
            "upi_transactions": upi_transactions,
            "latest_upi_transaction": latest_upi_transaction,
        }

    # ==========================================
    # ENTERPRISE EXTENSIONS: IMPERSONATION, AUDIT, HEALTH, OVERRIDE, BROADCAST
    # ==========================================

    def impersonate_tenant(
        self,
        tenant_id: int,
        current_super_admin: SuperAdmin,
    ) -> dict:
        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")
        if not tenant.is_active:
            raise ForbiddenException("Cannot impersonate an inactive or deactivated tenant")

        user = (
            self.db.query(User)
            .join(Role, Role.id == User.role_id)
            .filter(
                User.tenant_id == tenant_id,
                User.is_deleted.is_(False),
                User.is_active.is_(True),
                func.lower(Role.name).in_(["admin", "owner"]),
            )
            .order_by(User.id.asc())
            .first()
        )
        if not user:
            user = (
                self.db.query(User)
                .filter(
                    User.tenant_id == tenant_id,
                    User.is_deleted.is_(False),
                    User.is_active.is_(True),
                )
                .order_by(User.id.asc())
                .first()
            )

        if not user:
            raise NotFoundException("No active user found for this tenant to impersonate")

        token_data = {
            "sub": str(user.id),
            "tenant_id": tenant.id,
            "role": user.role.name if user.role else "admin",
            "store_id": user.store_id,
            "impersonated_by": current_super_admin.id,
        }
        token = create_access_token(
            token_data,
            expires_delta=timedelta(seconds=3600),
        )

        try:
            AuditService(self.db).log(
                tenant_id=tenant.id,
                user_id=user.id,
                action="TENANT_IMPERSONATED",
                resource="tenant",
                resource_id=tenant.id,
                details={
                    "impersonated_by_super_admin_id": current_super_admin.id,
                    "impersonated_by_email": current_super_admin.email,
                    "impersonated_user_id": user.id,
                    "impersonated_user_email": user.email,
                },
                commit=True,
            )
        except Exception:
            pass

        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": 3600,
            "tenant_id": tenant.id,
            "tenant_name": tenant.name,
            "impersonated_user_id": user.id,
            "impersonated_email": user.email,
            "impersonated_by_super_admin_id": current_super_admin.id,
        }

    def end_impersonation(
        self,
        tenant_id: int,
        current_super_admin: SuperAdmin,
    ) -> dict:
        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")

        try:
            AuditService(self.db).log(
                tenant_id=tenant.id,
                user_id=None,
                action="TENANT_IMPERSONATION_ENDED",
                resource="tenant",
                resource_id=tenant.id,
                details={
                    "ended_by_super_admin_id": current_super_admin.id,
                    "ended_by_email": current_super_admin.email,
                },
                commit=True,
            )
        except Exception:
            pass

        return {
            "success": True,
            "message": f"Impersonation session for tenant '{tenant.name}' ended successfully",
        }

    def list_audit_logs(
        self,
        page: int = 1,
        page_size: int = 20,
        action: Optional[str] = None,
        tenant_id: Optional[int] = None,
        entity_type: Optional[str] = None,
        search: Optional[str] = None,
    ) -> dict:
        query = self.db.query(AuditLog)

        if tenant_id is not None:
            query = query.filter(AuditLog.tenant_id == tenant_id)

        if action:
            clean_action = action.strip()
            if clean_action:
                query = query.filter(AuditLog.action.ilike(f"%{clean_action}%"))

        if entity_type:
            clean_entity = entity_type.strip()
            if clean_entity:
                query = query.filter(AuditLog.entity_type.ilike(f"%{clean_entity}%"))

        if search:
            clean_search = search.strip()
            if clean_search:
                term = f"%{clean_search}%"
                query = query.filter(
                    or_(
                        AuditLog.action.ilike(term),
                        AuditLog.entity_type.ilike(term),
                        AuditLog.entity_id.ilike(term),
                    )
                )

        total = query.count()
        total_pages = (total + page_size - 1) // page_size if total > 0 else 0

        if total == 0:
            return {
                "items": [],
                "page": page,
                "page_size": page_size,
                "total": 0,
                "total_pages": 0,
            }

        skip = (page - 1) * page_size
        items = (
            query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .offset(skip)
            .limit(page_size)
            .all()
        )

        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
        }

    def extend_trial(
        self,
        tenant_id: int,
        data: SuperAdminExtendTrialRequest,
        current_super_admin: SuperAdmin,
    ) -> dict:
        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")

        sub_service = SaaSSubscriptionService(self.db)
        sub = sub_service.get_current_subscription(tenant_id)
        if not sub:
            sub = sub_service.get_latest_subscription(tenant_id)

        now = datetime.utcnow()
        if not sub:
            sub = sub_service.create_initial_subscription(tenant_id=tenant_id, plan_code=tenant.plan or "basic")

        base_dt = sub.trial_end_date or tenant.subscription_end_date or now
        if base_dt < now:
            base_dt = now

        new_end = base_dt + timedelta(days=data.extension_days)
        sub.trial_end_date = new_end
        sub.current_period_end = new_end
        sub.status = "trialing"
        sub.cancel_at_period_end = False
        sub.cancelled_at = None

        tenant.current_subscription_id = sub.id
        tenant.subscription_status = "trial"
        tenant.subscription_end_date = new_end

        try:
            AuditService(self.db).log(
                tenant_id=tenant.id,
                user_id=None,
                action="TRIAL_EXTENDED",
                resource="saas_subscription",
                resource_id=sub.id,
                details={
                    "extension_days": data.extension_days,
                    "reason": data.reason,
                    "new_trial_end_date": new_end.isoformat(),
                    "extended_by_super_admin_id": current_super_admin.id,
                },
                commit=False,
            )
        except Exception:
            pass

        self.db.commit()
        return self.get_tenant_subscription(tenant_id)

    def override_plan(
        self,
        tenant_id: int,
        data: SuperAdminOverridePlanRequest,
        current_super_admin: SuperAdmin,
    ) -> dict:
        tenant = self.db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise NotFoundException("Tenant not found")

        sub_service = SaaSSubscriptionService(self.db)
        plan = sub_service.resolve_plan(plan_code=data.plan_code)

        sub = sub_service.get_current_subscription(tenant_id)
        if not sub:
            sub = sub_service.get_latest_subscription(tenant_id)

        now = datetime.utcnow()
        end_date = now + relativedelta(months=data.duration_months)

        if not sub:
            sub = SaaSSubscription(
                tenant_id=tenant_id,
                plan_id=plan.id,
                status="active",
                start_date=now,
                current_period_start=now,
                current_period_end=end_date,
                unit_price=plan.price,
                billing_interval=plan.billing_interval,
            )
            self.db.add(sub)
            self.db.flush()
            tenant.current_subscription_id = sub.id
        else:
            sub.plan_id = plan.id
            sub.status = "active"
            sub.current_period_start = now
            sub.current_period_end = end_date
            sub.unit_price = plan.price
            sub.currency = plan.currency
            sub.billing_interval = plan.billing_interval
            sub.pending_plan_id = None
            sub.scheduled_plan_id = None
            sub.cancel_at_period_end = False
            sub.cancelled_at = None
            tenant.current_subscription_id = sub.id

        tenant.plan = plan.code
        tenant.subscription_status = "active"
        tenant.subscription_end_date = end_date

        inv_number = f"INV-OVR-{tenant.id}-{secrets.token_hex(3).upper()}"
        invoice = SaaSInvoice(
            tenant_id=tenant.id,
            subscription_id=sub.id,
            invoice_number=inv_number,
            billing_reason=data.billing_reason,
            subtotal=plan.price,
            tax_amount=Decimal("0.00"),
            total_amount=plan.price,
            currency=plan.currency,
            status="paid",
            due_date=now,
            paid_at=now,
            notes=data.notes or f"Manual override to plan '{plan.code}' by Super Admin #{current_super_admin.id}",
        )
        self.db.add(invoice)

        try:
            AuditService(self.db).log(
                tenant_id=tenant.id,
                user_id=None,
                action="PLAN_MANUALLY_OVERRIDDEN",
                resource="saas_subscription",
                resource_id=sub.id,
                details={
                    "plan_code": plan.code,
                    "plan_id": plan.id,
                    "duration_months": data.duration_months,
                    "billing_reason": data.billing_reason,
                    "invoice_number": inv_number,
                    "overridden_by_super_admin_id": current_super_admin.id,
                },
                commit=False,
            )
        except Exception:
            pass

        self.db.commit()
        return self.get_tenant_subscription(tenant_id)

    def get_system_health(self) -> dict:
        now = datetime.utcnow()
        db_component = {"status": "healthy", "latency_ms": None, "message": "Connected"}
        try:
            t0 = time.time()
            self.db.execute(text("SELECT 1"))
            db_ms = round((time.time() - t0) * 1000, 2)
            db_component["latency_ms"] = db_ms
            db_component["message"] = f"Database responsive ({db_ms} ms)"
        except Exception as e:
            db_component["status"] = "down"
            db_component["message"] = f"Database connection error: {str(e)}"

        redis_component = {"status": "healthy", "latency_ms": None, "message": "Connected"}
        try:
            from app.core.redis_client import get_redis
            r = get_redis()
            t0 = time.time()
            r.ping()
            redis_ms = round((time.time() - t0) * 1000, 2)
            redis_component["latency_ms"] = redis_ms
            redis_component["message"] = f"Redis cache operational ({redis_ms} ms)"
        except Exception as e:
            redis_component["status"] = "degraded"
            redis_component["message"] = f"Redis in-memory fallback active ({str(e)})"

        overall_status = "healthy"
        if db_component["status"] == "down":
            overall_status = "down"
        elif redis_component["status"] != "healthy" or db_component["status"] != "healthy":
            overall_status = "degraded"

        from app.core.config import get_settings

        return {
            "status": overall_status,
            "timestamp": now,
            "environment": get_settings().APP_ENV,
            "version": "1.0.0",
            "database": db_component,
            "redis": redis_component,
        }

    def set_broadcast_announcement(
        self,
        data: BroadcastAnnouncementRequest,
        current_super_admin: SuperAdmin,
    ) -> dict:
        now = datetime.utcnow()
        payload = {
            "title": data.title.strip(),
            "message": data.message.strip(),
            "level": data.level,
            "is_active": data.is_active,
            "created_at": now.isoformat(),
            "expires_at": data.expires_at.isoformat() if data.expires_at else None,
            "created_by_super_admin_id": current_super_admin.id,
        }
        try:
            from app.core.redis_client import get_redis
            r = get_redis()
            r.set("platform:broadcast_announcement", json.dumps(payload))
        except Exception:
            pass
        _GLOBAL_ANNOUNCEMENT_STORE["current"] = payload
        return {
            "title": payload["title"],
            "message": payload["message"],
            "level": payload["level"],
            "is_active": payload["is_active"],
            "created_at": now,
            "expires_at": data.expires_at,
            "created_by_super_admin_id": current_super_admin.id,
        }

    def get_broadcast_announcement(self) -> dict:
        raw = None
        try:
            from app.core.redis_client import get_redis
            r = get_redis()
            val = r.get("platform:broadcast_announcement")
            if val:
                raw = json.loads(val.decode("utf-8") if isinstance(val, bytes) else str(val))
        except Exception:
            pass
        if not raw:
            raw = _GLOBAL_ANNOUNCEMENT_STORE.get("current")

        if not raw:
            return {
                "title": "",
                "message": "",
                "level": "info",
                "is_active": False,
                "created_at": datetime.utcnow(),
                "expires_at": None,
                "created_by_super_admin_id": None,
            }

        expires_at = (
            datetime.fromisoformat(raw["expires_at"])
            if raw.get("expires_at") and isinstance(raw["expires_at"], str)
            else raw.get("expires_at")
        )
        is_active = bool(raw.get("is_active", True))
        if is_active and expires_at is not None:
            expires_cmp = (
                expires_at.astimezone(timezone.utc).replace(tzinfo=None)
                if expires_at.tzinfo is not None
                else expires_at
            )
            if expires_cmp <= datetime.utcnow():
                is_active = False

        return {
            "title": raw["title"],
            "message": raw["message"],
            "level": raw.get("level", "info"),
            "is_active": is_active,
            "created_at": datetime.fromisoformat(raw["created_at"]) if isinstance(raw["created_at"], str) else raw["created_at"],
            "expires_at": expires_at,
            "created_by_super_admin_id": raw.get("created_by_super_admin_id"),
        }

    def delete_broadcast_announcement(self) -> dict:
        try:
            from app.core.redis_client import get_redis
            r = get_redis()
            r.delete("platform:broadcast_announcement")
        except Exception:
            pass
        _GLOBAL_ANNOUNCEMENT_STORE.pop("current", None)
        return {"success": True, "message": "Broadcast announcement deleted successfully"}
