from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.v1.manager.router import _require_manager
from app.core.exceptions import NotFoundException
from app.main import app
from app.services.manager_service import ManagerService


def make_user(role="manager", store_id=1, tenant_id=10):
    return SimpleNamespace(
        id=100, full_name="Test Manager", email="manager@test.com",
        phone=None, profile_photo=None, role=SimpleNamespace(name=role),
        store_id=store_id, tenant_id=tenant_id,
    )


def make_store(is_active=True):
    return SimpleNamespace(
        id=1, name="Test Store", is_active=is_active, code="TEST",
        address=None, city=None, district=None, state=None,
        pincode=None, phone=None, email=None,
    )


def make_service_and_db(store):
    db = Mock()
    query = db.query.return_value
    query.filter.return_value = query
    query.first.return_value = store
    return ManagerService.__new__(ManagerService), db, query


@pytest.mark.parametrize("active", [True, False])
def test_profile_returns_store_status(active):
    service, db, _ = make_service_and_db(make_store(active))
    result = service.get_manager_profile(db, make_user())
    assert result.store.id == 1
    assert result.store.is_active is active


def test_profile_without_assigned_store():
    service, db, _ = make_service_and_db(None)
    with pytest.raises(NotFoundException):
        service.get_manager_profile(db, make_user(store_id=None))
    db.query.assert_not_called()


def test_profile_store_not_found():
    service, db, _ = make_service_and_db(None)
    with pytest.raises(NotFoundException):
        service.get_manager_profile(db, make_user())


def test_profile_filters_by_store_and_tenant():
    service, db, query = make_service_and_db(None)
    with pytest.raises(NotFoundException):
        service.get_manager_profile(db, make_user(store_id=2, tenant_id=10))
    conditions = query.filter.call_args.args
    assert [(c.left.key, c.right.value) for c in conditions] == [
        ("id", 2), ("tenant_id", 10),
    ]


def test_non_manager_forbidden():
    with pytest.raises(HTTPException) as exc:
        _require_manager(make_user(role="cashier"))
    assert exc.value.status_code == 403


def test_profile_requires_token():
    response = TestClient(app).get("/api/v1/manager/profile")
    assert response.status_code in (401, 403)
