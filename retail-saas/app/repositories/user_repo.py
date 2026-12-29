from typing import Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.models.role import Role
from app.models.user import User
from app.models.user_store import UserStore


class UserRepository:
    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _build_scope_filters(
        store_id: Optional[int] = None,
        role: Optional[str] = None,
        role_id: Optional[int] = None,
    ) -> list:
        filters = [User.is_deleted.is_(False)]
        if store_id is not None:
            filters.append(
                or_(
                    User.store_id == store_id,
                    User.store_assignments.any(UserStore.store_id == store_id),
                )
            )
        if role_id is not None:
            filters.append(User.role_id == role_id)
        if role is not None and role.strip():
            role_clean = role.strip().lower()
            filters.append(User.role.has(func.lower(Role.name) == role_clean))
        return filters

    def create(self, user: User) -> User:
        self.db.add(user)
        self.db.flush()
        return user

    def get_by_id(
        self,
        user_id: int,
        tenant_id: Optional[int] = None,
        include_deleted: bool = False,
    ) -> Optional[User]:
        query = (
            self.db.query(User)
            .options(joinedload(User.role))
            .filter(User.id == user_id)
        )

        if tenant_id is not None:
            query = query.filter(User.tenant_id == tenant_id)

        if not include_deleted:
            query = query.filter(User.is_deleted.is_(False))

        return query.first()

    def get_by_email(
        self,
        email: str,
        tenant_id: Optional[int] = None,
        include_deleted: bool = False,
    ) -> Optional[User]:
        email = email.strip().lower()

        query = (
            self.db.query(User)
            .options(joinedload(User.role))
            .filter(func.lower(User.email) == email)
        )

        if tenant_id is not None:
            query = query.filter(User.tenant_id == tenant_id)

        if not include_deleted:
            query = query.filter(User.is_deleted.is_(False))

        return query.first()

    def get_active_user_by_phone(
        self,
        canonical_phone: str,
    ) -> Optional[User]:
        """
        Look up the single active, non-deleted user that owns the given
        canonical phone number across all tenants.

        Relies on the global UNIQUE(active_phone) constraint
        (migration b0621e5f93f9) to guarantee at most one result.

        Parameters
        ----------
        canonical_phone : str
            The 10-digit normalized Indian mobile number
            (already run through ``normalize_phone_number``).

        Returns
        -------
        User | None
            The matching active user, or ``None`` if no active user
            owns this phone.
        """
        return (
            self.db.query(User)
            .options(joinedload(User.role))
            .filter(
                User.phone == canonical_phone,
                User.is_deleted.is_(False),
            )
            .first()
        )

    def list_users(
        self,
        tenant_id: int,
        skip: int = 0,
        limit: int = 100,
        include_inactive: bool = False,
        store_id: Optional[int] = None,
        role: Optional[str] = None,
        role_id: Optional[int] = None,
    ) -> list[User]:
        filters = self._build_scope_filters(
            store_id=store_id,
            role=role,
            role_id=role_id,
        )
        query = (
            self.db.query(User)
            .options(joinedload(User.role))
            .filter(
                User.tenant_id == tenant_id,
                *filters,
            )
        )

        if not include_inactive:
            query = query.filter(
                User.is_active.is_(True)
            )

        users = (
            query
            .order_by(User.id.desc())
            .offset(skip)
            .limit(limit)
            .all()
        )

        for user in users:
            if user.role is not None:
                if user.role.permissions is None:
                    user.role.permissions = []

        return users

    def update(self, user: User) -> User:
        self.db.add(user)
        self.db.flush()
        return user

    def delete(self, user: User) -> None:
        self.db.delete(user)
        self.db.flush()

    def count(self, tenant_id: int) -> int:
        return (
            self.db.query(User)
            .filter(
                User.tenant_id == tenant_id,
                User.is_deleted.is_(False),
            )
            .count()
        )

    def get_counts(
        self,
        tenant_id: int,
        store_id: Optional[int] = None,
        role: Optional[str] = None,
        role_id: Optional[int] = None,
    ) -> dict[str, int]:
        from app.utils.pagination import count_boolean_flag
        extra = self._build_scope_filters(
            store_id=store_id,
            role=role,
            role_id=role_id,
        )
        return count_boolean_flag(self.db, User, tenant_id, User.is_active, extra_filters=extra)

    def count_filtered(
        self,
        tenant_id: int,
        include_inactive: bool = False,
        store_id: Optional[int] = None,
        role: Optional[str] = None,
        role_id: Optional[int] = None,
    ) -> int:
        filters = self._build_scope_filters(
            store_id=store_id,
            role=role,
            role_id=role_id,
        )
        query = self.db.query(User).filter(
            User.tenant_id == tenant_id,
            *filters,
        )
        if not include_inactive:
            query = query.filter(User.is_active.is_(True))
        return query.count()