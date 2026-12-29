
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import app.api.v1.users.router as users_router
import app.services.user_service as user_service
from app.core.database import ensure_standard_roles
from app.core.exceptions import ForbiddenException
from app.core.security import require_permission
from app.schemas.user import UserUpdate
from app.utils.constants import DEFAULT_ROLE_PERMISSIONS, UserRole


# ---------- FIX-4: Sales void permissions ----------

def make_user(role, permissions):
    return SimpleNamespace(
        role=SimpleNamespace(name=role, permissions=permissions)
    )


def check_permission(user, permission):
    checker = require_permission(permission)
    return checker(user=user)


def test_manager_can_void_sales():
    user = make_user("manager", ["sales:delete"])
    assert check_permission(user, "sales:delete") is user


def test_cashier_cannot_void_sales():
    user = make_user("cashier", ["sales:create", "sales:read"])

    with pytest.raises(ForbiddenException):
        check_permission(user, "sales:delete")


# ---------- FIX-1: Manager user-management scope ----------

@pytest.mark.parametrize(
    "role",
    ["admin", "owner", "superadmin", "manager"],
)
def test_manager_cannot_manage_privileged_roles(monkeypatch, role):
    monkeypatch.setattr(
        user_service,
        "get_user_assigned_store_ids",
        lambda user, db: [1],
    )

    service = user_service.UserService(MagicMock())
    target = SimpleNamespace(
        role=SimpleNamespace(name=role, permissions=[])
    )

    with pytest.raises(ForbiddenException):
        service._ensure_store_scope(target, 1)


def test_manager_can_manage_own_store_cashier(monkeypatch):
    monkeypatch.setattr(
        user_service,
        "get_user_assigned_store_ids",
        lambda user, db: [1],
    )

    service = user_service.UserService(MagicMock())
    target = SimpleNamespace(
        role=SimpleNamespace(name="cashier", permissions=[])
    )

    service._ensure_store_scope(target, 1)


def test_manager_cannot_manage_other_store_staff(monkeypatch):
    monkeypatch.setattr(
        user_service,
        "get_user_assigned_store_ids",
        lambda user, db: [2],
    )

    service = user_service.UserService(MagicMock())
    target = SimpleNamespace(
        role=SimpleNamespace(name="cashier", permissions=[])
    )

    with pytest.raises(ForbiddenException):
        service._ensure_store_scope(target, 1)


# ---------- FIX-5: Existing tenant permission sync ----------

def test_existing_system_manager_gets_new_permissions():
    db = MagicMock()

    tenant = SimpleNamespace(id=10, is_active=True)

    manager = SimpleNamespace(
        id=5,
        tenant_id=10,
        name="manager",
        is_system=True,
        permissions=["users:read"],
    )

    tenant_query = MagicMock()
    tenant_query.filter.return_value.all.return_value = [tenant]

    role_query = MagicMock()
    role_query.filter.return_value.all.return_value = [manager]

    db.query.side_effect = [tenant_query, role_query]

    ensure_standard_roles(db)

    expected = set(DEFAULT_ROLE_PERMISSIONS[UserRole.MANAGER])

    assert expected.issubset(set(manager.permissions))
    assert db.commit.called


# ---------- FIX-1: User router store restrictions ----------

def test_manager_without_store_cannot_create_staff(monkeypatch):
    monkeypatch.setattr(
        users_router,
        "is_tenant_wide_authorized",
        lambda user, db: False,
    )
    monkeypatch.setattr(
        users_router,
        "get_user_assigned_store_ids",
        lambda user, db: [],
    )

    manager = SimpleNamespace(id=1, store_id=None)

    with pytest.raises(ForbiddenException):
        users_router._resolve_user_create_store_id(
            MagicMock(), manager, None
        )


def test_manager_cannot_create_staff_for_another_store(monkeypatch):
    monkeypatch.setattr(
        users_router,
        "is_tenant_wide_authorized",
        lambda user, db: False,
    )
    monkeypatch.setattr(
        users_router,
        "get_user_assigned_store_ids",
        lambda user, db: [1],
    )

    manager = SimpleNamespace(id=1, store_id=1)

    with pytest.raises(ForbiddenException):
        users_router._resolve_user_create_store_id(
            MagicMock(), manager, 2
        )


def test_manager_cannot_update_staff_to_another_store(monkeypatch):
    manager = SimpleNamespace(
        id=1,
        tenant_id=10,
        store_id=1,
    )

    monkeypatch.setattr(
        users_router,
        "_get_authorized_target_user",
        lambda db, current_user, user_id: (
            SimpleNamespace(id=user_id), 1
        ),
    )

    data = UserUpdate(store_id=2)

    with pytest.raises(ForbiddenException):
        users_router.update_user(
            user_id=2,
            data=data,
            current_user=manager,
            db=MagicMock(),
        )
