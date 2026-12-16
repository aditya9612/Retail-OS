
from typing import Optional

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from app.core.security import get_password_hash
from app.models.role import Role
from app.models.saas_plan_entitlement import EntitlementDimension
from app.models.store import Store
from app.models.user import User
from app.repositories.user_repo import UserRepository
from app.schemas.user import (
    MyProfileUpdate,
    StoreUserItem,
    StoreUsersSummary,
    UserCreate,
    UserUpdate,
    UsersByStoreResponse,
)
from app.services.saas_entitlement_service import SaaSEntitlementService
from app.utils.phone import normalize_phone_number


class UserService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = UserRepository(db)

    @staticmethod
    def _is_privileged_role(role: Role) -> bool:
        """
        Identifies roles that store-scoped users must not assign or manage.

        Protected role names:
        - admin
        - owner
        - superadmin
        - manager

        Also protects roles with tenant-wide permissions.
        """
        role_name = (role.name or "").strip().lower()

        if role_name in {"admin", "owner", "superadmin", "manager"}:
            return True

        perms = role.permissions or []

        if "*" in perms or "stores:write" in perms:
            return True

        return False

    @staticmethod
    def _ensure_store_scope(
        user: User,
        current_user_store_id: Optional[int],
    ) -> None:
        """Ensure a store-scoped actor can access only users in their store."""
        if current_user_store_id is None:
            return

        if user.store_id != current_user_store_id:
            raise ForbiddenException(
                "Access denied: cannot manage users outside your assigned store"
            )

        if user.role and UserService._is_privileged_role(user.role):
            raise ForbiddenException(
                "Store-scoped users cannot manage administrator or manager accounts"
            )

    def create_user(
        self,
        tenant_id: int,
        data: UserCreate,
        current_user_store_id: Optional[int] = None,
    ) -> User:
        if tenant_id is None:
            raise ConflictException("Tenant is required")

        email = str(data.email).strip().lower()

        existing = self.repo.get_by_email(email, tenant_id)

        if existing:
            raise ConflictException("Email already registered")

        role = None

        if data.role_id is not None:
            role = (
                self.db.query(Role)
                .filter(
                    Role.id == data.role_id,
                    Role.tenant_id == tenant_id,
                )
                .first()
            )

        elif getattr(data, "role", None):
            role_str = str(data.role).strip().lower()

            role = (
                self.db.query(Role)
                .filter(
                    func.lower(Role.name) == role_str,
                    Role.tenant_id == tenant_id,
                )
                .first()
            )

            if not role:
                from app.utils.constants import (
                    DEFAULT_ROLE_DESCRIPTIONS,
                    DEFAULT_ROLE_PERMISSIONS,
                )

                if role_str in DEFAULT_ROLE_PERMISSIONS:
                    role = Role(
                        tenant_id=tenant_id,
                        name=role_str,
                        description=DEFAULT_ROLE_DESCRIPTIONS.get(role_str),
                        permissions=DEFAULT_ROLE_PERMISSIONS[role_str],
                        is_system=True,
                    )
                    self.db.add(role)
                    self.db.flush()

        if not role:
            raise NotFoundException(
                "Role not found. Use GET /api/v1/roles to get valid Roles."
            )

        if (
            current_user_store_id is not None
            and self._is_privileged_role(role)
        ):
            raise ForbiddenException(
                "Store-scoped users cannot assign administrator, owner, "
                "superadmin, or manager roles"
            )

        # A store-scoped user can create staff only in their own store.
        effective_store_id = data.store_id

        if current_user_store_id is not None:
            if (
                effective_store_id is not None
                and effective_store_id != current_user_store_id
            ):
                raise ForbiddenException(
                    "Cannot create a user for another store"
                )

            effective_store_id = current_user_store_id

        if effective_store_id is not None:
            store = (
                self.db.query(Store)
                .filter(
                    Store.id == effective_store_id,
                    Store.tenant_id == tenant_id,
                    Store.is_active.is_(True),
                )
                .first()
            )

            if not store:
                raise NotFoundException("Store not found or inactive")

        # Atomic tenant lock and quota check.
        entitlement_svc = SaaSEntitlementService(self.db)
        entitlement_svc.require_limit(
            tenant_id=tenant_id,
            dimension=EntitlementDimension.USERS,
            requested_amount=1,
            lock_tenant=True,
        )

        canonical_phone = None

        if data.phone:
            canonical_phone = normalize_phone_number(data.phone)

            existing_phone_user = self.repo.get_active_user_by_phone(
                canonical_phone
            )

            if existing_phone_user:
                raise ConflictException(
                    "Phone number is already registered"
                )

        user = User(
            tenant_id=tenant_id,
            email=email,
            full_name=data.full_name.strip(),
            phone=canonical_phone,
            store_id=effective_store_id,
            role_id=role.id,
            hashed_password=get_password_hash(data.password),
            is_active=True,
            is_deleted=False,
            pancard=getattr(data, "pancard", None),
            addhar_card=getattr(data, "addhar_card", None),
            profile_photo=getattr(data, "profile_photo", None),
            pan_number=getattr(data, "pan_number", None),
            addhar_number=getattr(data, "addhar_number", None),
        )

        try:
            user = self.repo.create(user)
            self.db.commit()
            self.db.refresh(user)
            return user

        except IntegrityError as exc:
            self.db.rollback()

            if (
                "uq_users_active_phone" in str(exc)
                or "active_phone" in str(exc).lower()
            ):
                raise ConflictException(
                    "Phone number is already registered"
                ) from exc

            raise ConflictException("User already exists") from exc

    def list_roles(self, tenant_id: int) -> list[Role]:
        if tenant_id is None:
            raise ConflictException("Tenant is required")

        roles = (
            self.db.query(Role)
            .filter(Role.tenant_id == tenant_id)
            .order_by(Role.id.asc())
            .all()
        )

        for role in roles:
            if role.permissions is None:
                role.permissions = []

        return roles

    def get_user(self, tenant_id: int, user_id: int) -> User:
        if user_id <= 0:
            raise NotFoundException("User not found")

        user = self.repo.get_by_id(
            user_id=user_id,
            tenant_id=tenant_id,
            include_deleted=False,
        )

        if not user:
            raise NotFoundException("User not found")

        if user.role is not None and user.role.permissions is None:
            user.role.permissions = []

        return user

    def list_users(
        self,
        tenant_id: int,
        skip: int = 0,
        limit: int = 20,
        include_inactive: bool = False,
        store_id: int | None = None,
    ) -> list[User]:
        if skip < 0:
            skip = 0

        if limit < 1:
            limit = 20

        if limit > 100:
            limit = 100

        return self.repo.list_users(
            tenant_id=tenant_id,
            skip=skip,
            limit=limit,
            include_inactive=include_inactive,
            store_id=store_id,
        )

    def list_users_with_counts(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        include_inactive: bool = False,
        store_id: int | None = None,
    ) -> dict:
        from app.utils.pagination import compute_total_pages

        skip = (page - 1) * page_size

        users = self.list_users(
            tenant_id=tenant_id,
            skip=skip,
            limit=page_size,
            include_inactive=include_inactive,
            store_id=store_id,
        )

        total = self.repo.count_filtered(
            tenant_id=tenant_id,
            include_inactive=include_inactive,
            store_id=store_id,
        )

        counts = self.repo.get_counts(
            tenant_id=tenant_id,
            store_id=store_id,
        )

        return {
            "success": True,
            "message": (
                "Users retrieved successfully"
                if users
                else "No users found"
            ),
            "items": users,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": compute_total_pages(total, page_size),
            "counts": counts,
        }

    def update_user(
        self,
        tenant_id: int,
        user_id: int,
        data: UserUpdate,
        current_user_store_id: Optional[int] = None,
    ) -> User:
        user = self.get_user(tenant_id, user_id)

        # Verify the target user before allowing any changes.
        self._ensure_store_scope(user, current_user_store_id)

        update_data = data.model_dump(exclude_unset=True)

        if not update_data:
            raise ConflictException("No fields provided for update")

        if "role_id" in update_data:
            role = (
                self.db.query(Role)
                .filter(
                    Role.id == update_data["role_id"],
                    Role.tenant_id == tenant_id,
                )
                .first()
            )

            if not role:
                raise NotFoundException(
                    "Role not found. Use GET /api/v1/roles to get valid Role IDs."
                )

            if (
                current_user_store_id is not None
                and self._is_privileged_role(role)
            ):
                raise ForbiddenException(
                    "Store-scoped users cannot assign administrator, "
                    "owner, superadmin, or manager roles"
                )

        if "store_id" in update_data:
            store_id = update_data["store_id"]

            # Explicit null is not allowed for store-scoped actors.
            if current_user_store_id is not None:
                if store_id != current_user_store_id:
                    raise ForbiddenException(
                        "Cannot remove or reassign a user's store assignment"
                    )

            if store_id is not None:
                store = (
                    self.db.query(Store)
                    .filter(
                        Store.id == store_id,
                        Store.tenant_id == tenant_id,
                        Store.is_active.is_(True),
                    )
                    .first()
                )

                if not store:
                    raise NotFoundException("Store not found or inactive")

        if "full_name" in update_data:
            full_name = update_data["full_name"].strip()

            if not full_name:
                raise ConflictException("Full name cannot be empty")

            update_data["full_name"] = full_name

        for identifier_field, identifier_label in (
            ("pan_number", "PAN number"),
            ("addhar_number", "Aadhaar number"),
        ):
            identifier = update_data.get(identifier_field)

            if (
                identifier is None
                or identifier == getattr(user, identifier_field)
            ):
                continue

            duplicate = (
                self.db.query(User.id)
                .filter(
                    User.tenant_id == tenant_id,
                    User.is_deleted.is_(False),
                    getattr(User, identifier_field) == identifier,
                    User.id != user.id,
                )
                .first()
            )

            if duplicate:
                raise ConflictException(
                    f"{identifier_label} is already in use"
                )

        if "password" in update_data:
            password = update_data.pop("password")

            if password:
                update_data["hashed_password"] = get_password_hash(password)

        if "phone" in update_data:
            raw_phone = update_data["phone"]

            if raw_phone:
                canonical_phone = normalize_phone_number(raw_phone)
                update_data["phone"] = canonical_phone

                if canonical_phone != user.phone:
                    existing_phone_user = (
                        self.repo.get_active_user_by_phone(canonical_phone)
                    )

                    if (
                        existing_phone_user
                        and existing_phone_user.id != user.id
                    ):
                        raise ConflictException(
                            "Phone number is already in use"
                        )
            else:
                update_data["phone"] = None

        try:
            for key, value in update_data.items():
                setattr(user, key, value)

            user = self.repo.update(user)
            self.db.commit()
            self.db.refresh(user)
            return user

        except IntegrityError as exc:
            self.db.rollback()

            if (
                "uq_users_active_phone" in str(exc)
                or "active_phone" in str(exc).lower()
            ):
                raise ConflictException(
                    "Phone number is already in use"
                ) from exc

            raise ConflictException(
                "Failed to update user due to a conflict"
            ) from exc

    def update_my_profile(
        self,
        tenant_id: int,
        user_id: int,
        data: MyProfileUpdate,
    ) -> User:
        user = self.get_user(tenant_id, user_id)

        update_data = data.model_dump(exclude_unset=True)

        if not update_data:
            raise ConflictException("No fields provided for update")

        if "full_name" in update_data:
            full_name = update_data["full_name"].strip()

            if not full_name:
                raise ConflictException(
                    "Full name cannot be empty"
                )

            update_data["full_name"] = full_name

        if "phone" in update_data:
            raw_phone = update_data["phone"]

            if raw_phone:
                canonical_phone = normalize_phone_number(raw_phone)
                update_data["phone"] = canonical_phone

                if canonical_phone != user.phone:
                    existing_phone_user = (
                        self.repo.get_active_user_by_phone(canonical_phone)
                    )

                    if (
                        existing_phone_user
                        and existing_phone_user.id != user.id
                    ):
                        raise ConflictException(
                            "Phone number is already in use"
                        )
            else:
                update_data["phone"] = None

        try:
            for key, value in update_data.items():
                setattr(user, key, value)

            user = self.repo.update(user)
            self.db.commit()
            self.db.refresh(user)
            return user

        except IntegrityError as exc:
            self.db.rollback()

            if (
                "uq_users_active_phone" in str(exc)
                or "active_phone" in str(exc).lower()
            ):
                raise ConflictException(
                    "Phone number is already in use"
                ) from exc

            raise ConflictException(
                "Failed to update profile due to a conflict"
            ) from exc

    def set_user_active(
        self,
        tenant_id: int,
        user_id: int,
        current_user_id: int,
        is_active: bool,
        current_user_store_id: Optional[int] = None,
    ) -> User:
        user = self.repo.get_by_id(
            user_id=user_id,
            tenant_id=tenant_id,
            include_deleted=True,
        )

        if not user:
            raise NotFoundException("User not found")

        self._ensure_store_scope(user, current_user_store_id)

        if user.is_deleted:
            raise ConflictException(
                "Deleted user cannot be activated"
            )

        if is_active:
            if user.is_active:
                raise ConflictException("User is already active")

            entitlement_svc = SaaSEntitlementService(self.db)
            entitlement_svc.require_limit(
                tenant_id=tenant_id,
                dimension=EntitlementDimension.USERS,
                requested_amount=1,
                lock_tenant=True,
            )

        else:
            if user.id == current_user_id:
                raise ConflictException(
                    "You cannot deactivate your own account"
                )

            if user.role and user.role.name.lower() == "owner":
                raise ConflictException(
                    "Store Owner account cannot be deactivated"
                )

            if not user.is_active:
                raise ConflictException("User is already inactive")

        user.is_active = is_active
        user = self.repo.update(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def delete_user(
        self,
        tenant_id: int,
        user_id: int,
        current_user_id: int,
        current_user_store_id: Optional[int] = None,
    ) -> None:
        user = self.repo.get_by_id(
            user_id=user_id,
            tenant_id=tenant_id,
            include_deleted=True,
        )

        if not user:
            raise NotFoundException("User not found")

        self._ensure_store_scope(user, current_user_store_id)

        if user.id == current_user_id:
            raise ConflictException(
                "You cannot delete your own account"
            )

        if user.role and user.role.name.lower() == "owner":
            raise ConflictException(
                "Store Owner account cannot be deleted"
            )

        if user.is_deleted:
            raise ConflictException("User is already deleted")

        user.is_deleted = True
        user.is_active = False

        self.repo.update(user)
        self.db.commit()

    def assign_store(
        self,
        tenant_id: int,
        user_id: int,
        store_id: int,
        current_user_store_id: Optional[int] = None,
    ) -> User:
        if current_user_store_id is not None:
            raise ForbiddenException(
                "Only tenant administrators can assign users to stores"
            )

        user = self.get_user(tenant_id, user_id)

        store = (
            self.db.query(Store)
            .filter(
                Store.id == store_id,
                Store.tenant_id == tenant_id,
                Store.is_active.is_(True),
            )
            .first()
        )

        if not store:
            raise NotFoundException("Store not found or inactive")

        user.store_id = store.id
        user = self.repo.update(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def remove_store(
        self,
        tenant_id: int,
        user_id: int,
        store_id: Optional[int] = None,
        current_user_store_id: Optional[int] = None,
    ) -> tuple[User, int]:
        if current_user_store_id is not None:
            raise ForbiddenException(
                "Store-scoped users cannot remove store assignments"
            )

        user = self.get_user(tenant_id, user_id)

        if user.store_id is None:
            raise ConflictException(
                "User is not currently assigned to any store"
            )

        if store_id is not None and user.store_id != store_id:
            raise ConflictException(
                f"User is assigned to store {user.store_id}, not store {store_id}"
            )

        previous_store_id = user.store_id
        user.store_id = None

        user = self.repo.update(user)
        self.db.commit()
        self.db.refresh(user)

        return user, previous_store_id

    def get_users_by_store(
        self,
        tenant_id: int,
        current_user_store_id: Optional[int] = None,
        store_id: Optional[int] = None,
        role: Optional[str] = None,
        role_id: Optional[int] = None,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        include_unassigned: bool = True,
    ):
        # Determine effective store filter.
        effective_store_id = store_id

        if current_user_store_id is not None:
            if (
                store_id is not None
                and store_id != current_user_store_id
            ):
                raise ForbiddenException(
                    "Access denied to another store"
                )

            effective_store_id = current_user_store_id
            include_unassigned = False

        # Fetch active stores belonging to the tenant.
        store_query = self.db.query(Store).filter(
            Store.tenant_id == tenant_id,
            Store.is_active.is_(True),
        )

        if effective_store_id is not None:
            store_query = store_query.filter(
                Store.id == effective_store_id
            )

        stores = store_query.order_by(Store.id.asc()).all()

        if effective_store_id is not None and not stores:
            raise NotFoundException("Store not found or inactive")

        # Fetch non-deleted users belonging to the tenant.
        user_query = (
            self.db.query(User)
            .options(joinedload(User.role))
            .filter(
                User.tenant_id == tenant_id,
                User.is_deleted.is_(False),
            )
        )

        if effective_store_id is not None:
            user_query = user_query.filter(
                User.store_id == effective_store_id
            )

        if role_id is not None:
            user_query = user_query.filter(
                User.role_id == role_id
            )

        if role is not None and role.strip():
            role_clean = role.strip().lower()

            user_query = (
                user_query.join(User.role)
                .filter(func.lower(Role.name) == role_clean)
            )

        if is_active is not None:
            user_query = user_query.filter(
                User.is_active.is_(is_active)
            )

        if search and search.strip():
            term = f"%{search.strip().lower()}%"

            user_query = user_query.filter(
                or_(
                    func.lower(User.full_name).like(term),
                    func.lower(User.email).like(term),
                    User.phone.like(term),
                )
            )

        users = user_query.order_by(User.id.asc()).all()

        # Group users by store_id.
        from collections import defaultdict

        users_by_store: dict[Optional[int], list[StoreUserItem]] = (
            defaultdict(list)
        )

        for user in users:
            role_name = user.role.name if user.role else "unknown"

            item = StoreUserItem(
                id=user.id,
                full_name=user.full_name,
                email=user.email,
                phone=user.phone,
                role_id=user.role_id,
                role_name=role_name,
                is_active=user.is_active,
                created_at=user.created_at,
            )

            users_by_store[user.store_id].append(item)

        # Build store summaries.
        store_summaries: list[StoreUsersSummary] = []
        total_assigned_count = 0

        for store in stores:
            store_users = users_by_store.get(store.id, [])
            total_assigned_count += len(store_users)

            store_summaries.append(
                StoreUsersSummary(
                    store_id=store.id,
                    store_name=store.name,
                    store_code=store.code,
                    is_main=store.is_main,
                    total_users=len(store_users),
                    users=store_users,
                )
            )

    
        if (
            include_unassigned
            and effective_store_id is None
            and current_user_store_id is None
        ):
            unassigned_users = users_by_store.get(None, [])

            if unassigned_users or not stores:
                total_assigned_count += len(unassigned_users)

                store_summaries.append(
                    StoreUsersSummary(
                        store_id=None,
                        store_name="Unassigned / Head Office",
                        store_code=None,
                        is_main=False,
                        total_users=len(unassigned_users),
                        users=unassigned_users,
                    )
                )

        return UsersByStoreResponse(
            total_stores=len(stores),
            total_users=total_assigned_count,
            stores=store_summaries,
        )
