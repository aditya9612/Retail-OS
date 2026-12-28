
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import (
    AppException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from app.core.security import get_password_hash, get_user_assigned_store_ids
from app.models.role import Role
from app.models.saas_plan_entitlement import EntitlementDimension
from app.models.store import Store
from app.models.user import User
from app.models.user_store import UserStore
from app.repositories.user_repo import UserRepository
from app.schemas.user import (
    UserCreate,
    UserUpdate,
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
    def _dedupe_store_ids(*collections: Optional[list[int] | int]) -> list[int]:
        ids: list[int] = []
        for col in collections:
            if col is None:
                continue
            items = [col] if isinstance(col, int) else col
            for sid in items:
                if sid is not None:
                    val = int(sid)
                    if val not in ids:
                        ids.append(val)
        return ids

    def _validate_and_sync_user_stores(
        self,
        user: User,
        tenant_id: int,
        target_store_ids: list[int],
        primary_store_id: Optional[int] = None,
    ) -> list[Store]:
        deduped = self._dedupe_store_ids(target_store_ids)
        if not deduped:
            user.store_assignments.clear()
            self.db.flush()
            user.store_id = None
            return []

        stores = (
            self.db.query(Store)
            .filter(
                Store.id.in_(deduped),
                Store.tenant_id == tenant_id,
                Store.is_active.is_(True),
            )
            .all()
        )
        store_map = {s.id: s for s in stores}
        if len(store_map) != len(deduped):
            raise NotFoundException("Store not found or inactive")

        if primary_store_id is not None:
            if int(primary_store_id) not in deduped:
                raise AppException(
                    "primary_store_id must be one of the assigned store_ids",
                    status_code=422,
                )
            eff_primary = int(primary_store_id)
        else:
            eff_primary = deduped[0]

        user.store_assignments.clear()
        self.db.flush()
        for sid in deduped:
            user.store_assignments.append(
                UserStore(
                    tenant_id=tenant_id,
                    user_id=user.id,
                    store_id=sid,
                    is_primary=(sid == eff_primary),
                )
            )
        user.store_id = eff_primary
        return [store_map[sid] for sid in deduped]

    def _ensure_store_scope(
        self,
        user: User,
        current_user_store_id: Optional[int],
    ) -> None:
        """Ensure a store-scoped actor can access only users in their store."""
        if current_user_store_id is None:
            return

        assigned_ids = get_user_assigned_store_ids(user, self.db)
        if int(current_user_store_id) not in assigned_ids:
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
        requested_store_ids = self._dedupe_store_ids(
            data.store_id,
            getattr(data, "store_ids", None),
        )

        if current_user_store_id is not None:
            if any(sid != int(current_user_store_id) for sid in requested_store_ids):
                raise ForbiddenException(
                    "Cannot create a user for another store"
                )
            requested_store_ids = [int(current_user_store_id)]

        effective_store_id = (
            int(data.store_id)
            if data.store_id is not None
            else (requested_store_ids[0] if requested_store_ids else None)
        )

        if requested_store_ids:
            active_count = (
                self.db.query(Store.id)
                .filter(
                    Store.id.in_(requested_store_ids),
                    Store.tenant_id == tenant_id,
                    Store.is_active.is_(True),
                )
                .count()
            )
            if active_count != len(requested_store_ids):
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
            if requested_store_ids:
                self._validate_and_sync_user_stores(
                    user,
                    tenant_id,
                    requested_store_ids,
                    primary_store_id=effective_store_id,
                )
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
        role: str | None = None,
        role_id: int | None = None,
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
            role=role,
            role_id=role_id,
        )

    def list_users_with_counts(
        self,
        tenant_id: int,
        page: int = 1,
        page_size: int = 20,
        include_inactive: bool = False,
        store_id: int | None = None,
        role: str | None = None,
        role_id: int | None = None,
    ) -> dict:
        from app.utils.pagination import compute_total_pages

        skip = (page - 1) * page_size

        users = self.list_users(
            tenant_id=tenant_id,
            skip=skip,
            limit=page_size,
            include_inactive=include_inactive,
            store_id=store_id,
            role=role,
            role_id=role_id,
        )

        total = self.repo.count_filtered(
            tenant_id=tenant_id,
            include_inactive=include_inactive,
            store_id=store_id,
            role=role,
            role_id=role_id,
        )

        counts = self.repo.get_counts(
            tenant_id=tenant_id,
            store_id=store_id,
            role=role,
            role_id=role_id,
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
        current_user_id: Optional[int] = None,
    ) -> User:
        user = self.get_user(tenant_id, user_id)

        # Verify the target user before allowing any changes.
        self._ensure_store_scope(user, current_user_store_id)

        update_data = data.model_dump(exclude_unset=True)

        if not update_data:
            raise ConflictException("No fields provided for update")

        if "is_active" in update_data:
            target_is_active = update_data["is_active"]

            if target_is_active is False:
                if (
                    current_user_id is not None
                    and user.id == current_user_id
                ):
                    raise ConflictException(
                        "You cannot deactivate your own account"
                    )

                if user.role and user.role.name.lower() == "owner":
                    raise ConflictException(
                        "Store Owner account cannot be deactivated"
                    )
            elif target_is_active is True and not user.is_active:
                entitlement_svc = SaaSEntitlementService(self.db)
                entitlement_svc.require_limit(
                    tenant_id=tenant_id,
                    dimension=EntitlementDimension.USERS,
                    requested_amount=1,
                    lock_tenant=True,
                )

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

        sync_stores_requested = False
        target_store_ids: list[int] = []
        target_primary_store_id: Optional[int] = None

        if "store_ids" in update_data:
            raw_sids = update_data.pop("store_ids")
            if current_user_store_id is not None:
                raise ForbiddenException(
                    "Cannot remove or reassign a user's store assignment"
                )
            sync_stores_requested = True
            target_store_ids = self._dedupe_store_ids(
                update_data.get("store_id"),
                raw_sids,
            )
            target_primary_store_id = (
                update_data.get("store_id")
                if update_data.get("store_id") is not None
                else (target_store_ids[0] if target_store_ids else None)
            )
            update_data.pop("store_id", None)
        elif "store_id" in update_data:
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
                existing_ids = get_user_assigned_store_ids(user, self.db)
                sync_stores_requested = True
                if len(existing_ids) > 1:
                    target_store_ids = self._dedupe_store_ids(store_id, existing_ids)
                else:
                    target_store_ids = [int(store_id)]
                target_primary_store_id = int(store_id)
            else:
                sync_stores_requested = True
                target_store_ids = []
                target_primary_store_id = None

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

            if sync_stores_requested:
                self._validate_and_sync_user_stores(
                    user,
                    tenant_id,
                    target_store_ids,
                    primary_store_id=target_primary_store_id,
                )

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
        store_id: Optional[int] = None,
        store_ids: Optional[list[int]] = None,
        primary_store_id: Optional[int] = None,
        replace: Optional[bool] = None,
        current_user_store_id: Optional[int] = None,
    ) -> User:
        if current_user_store_id is not None:
            raise ForbiddenException(
                "Only tenant administrators can assign users to stores"
            )

        user = self.get_user(tenant_id, user_id)
        requested_ids = self._dedupe_store_ids(store_ids, store_id)
        if not requested_ids:
            raise AppException("Either store_id or store_ids must be provided", status_code=422)

        existing_ids = get_user_assigned_store_ids(user, self.db)
        eff_replace = True if replace is None else bool(replace)

        if eff_replace:
            final_ids = requested_ids
        else:
            final_ids = self._dedupe_store_ids(existing_ids, requested_ids)

        if primary_store_id is not None:
            eff_primary = int(primary_store_id)
        elif store_ids is not None:
            eff_primary = (
                int(user.store_id)
                if (not eff_replace and user.store_id is not None and int(user.store_id) in final_ids)
                else final_ids[0]
            )
        else:
            eff_primary = (
                int(user.store_id)
                if (not eff_replace and user.store_id is not None and int(user.store_id) in final_ids)
                else int(store_id)
            )

        self._validate_and_sync_user_stores(
            user,
            tenant_id,
            final_ids,
            primary_store_id=eff_primary,
        )
        user = self.repo.update(user)
        self.db.commit()
        self.db.refresh(user)
        return user

    def remove_store(
        self,
        tenant_id: int,
        user_id: int,
        store_id: Optional[int] = None,
        store_ids: Optional[list[int]] = None,
        current_user_store_id: Optional[int] = None,
    ) -> tuple[User, int, list[int]]:
        if current_user_store_id is not None:
            raise ForbiddenException(
                "Store-scoped users cannot remove store assignments"
            )

        user = self.get_user(tenant_id, user_id)
        existing_ids = get_user_assigned_store_ids(user, self.db)

        if not existing_ids:
            raise ConflictException(
                "User is not currently assigned to any store"
            )

        to_remove = self._dedupe_store_ids(store_ids, store_id)
        if not to_remove:
            to_remove = list(existing_ids)
        else:
            for sid in to_remove:
                if sid not in existing_ids:
                    if len(existing_ids) == 1 and len(to_remove) == 1:
                        raise ConflictException(
                            f"User is assigned to store {existing_ids[0]}, not store {sid}"
                        )
                    raise ConflictException(
                        f"User is not assigned to store {sid} (assigned stores: {existing_ids})"
                    )

        previous_store_id = (
            int(user.store_id)
            if (user.store_id is not None and int(user.store_id) in to_remove)
            else (int(user.store_id) if user.store_id is not None else existing_ids[0])
        )
        remaining_ids = [sid for sid in existing_ids if sid not in to_remove]
        next_primary = (
            int(user.store_id)
            if (user.store_id is not None and int(user.store_id) in remaining_ids)
            else (remaining_ids[0] if remaining_ids else None)
        )

        self._validate_and_sync_user_stores(
            user,
            tenant_id,
            remaining_ids,
            primary_store_id=next_primary,
        )

        user = self.repo.update(user)
        self.db.commit()
        self.db.refresh(user)

        return user, previous_store_id, to_remove
