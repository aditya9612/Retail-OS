import uuid
from datetime import date
from types import SimpleNamespace

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.constants import permissions
from app.core.database import SessionLocal
from app.core.exceptions import ForbiddenException
from app.core.security import get_password_hash
from app.main import app
from app.models.role import Role
from app.models.user import User
from app.schemas.store_expense import VALID_EXPENSE_CATEGORIES
from app.services.batch_allocation_service import BatchAllocationService

client = TestClient(app)


def _setup_tenant():
    uid = uuid.uuid4().hex[:8]
    email = f"perm-owner-{uid}@test.com"
    reg = client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Perm Align {uid}",
            "slug": f"pa-{uid}",
            "email": email,
            "admin_name": "Perm Owner",
            "password": "Password123!",
        },
    )
    assert reg.status_code in (200, 201), reg.text
    tenant_id = reg.json()["tenant_id"]

    login = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    assert login.status_code == 200, login.text
    owner_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    store_res = client.post(
        "/api/v1/stores",
        json={"name": f"Main Store {uid}", "code": f"PA{uid[:4].upper()}"},
        headers=owner_headers,
    )
    assert store_res.status_code == 201, store_res.text
    return tenant_id, store_res.json()["id"], owner_headers


def _create_user_headers(tenant_id: int, store_id: int | None, role_perms: list[str]) -> dict[str, str]:
    uid = uuid.uuid4().hex[:8]
    user_email = f"custom-{uid}@test.com"
    db = SessionLocal()
    try:
        role = Role(
            tenant_id=tenant_id,
            name=f"role_{uid}",
            permissions=role_perms,
            is_system=False,
        )
        db.add(role)
        db.flush()

        user = User(
            tenant_id=tenant_id,
            store_id=store_id,
            role_id=role.id,
            email=user_email,
            password_hash=get_password_hash("Password123!"),
            full_name=f"User {uid}",
            is_active=True,
            is_deleted=False,
        )
        db.add(user)
        db.commit()
    finally:
        db.close()

    login = client.post(
        "/api/v1/auth/login",
        json={"email": user_email, "password": "Password123!"},
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _collect_dependant_perms(dependant) -> list[tuple[str, ...]]:
    found: list[tuple[str, ...]] = []
    for dep in dependant.dependencies:
        call = dep.call
        if getattr(call, "__name__", None) == "checker" and getattr(call, "__closure__", None):
            for cell in call.__closure__:
                val = cell.cell_contents
                if isinstance(val, tuple) and val and all(isinstance(x, str) and ":" in x for x in val):
                    found.append(val)
        found.extend(_collect_dependant_perms(dep))
    return found


def _extract_route_permissions() -> dict[str, list[tuple[str, ...]]]:
    """Collect require_permission(...) tuples configured on every API route."""
    route_perms: dict[str, list[tuple[str, ...]]] = {}
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/v1"):
            continue
        found = _collect_dependant_perms(route.dependant)
        if found:
            methods = ",".join(sorted(route.methods or []))
            route_perms[f"{methods} {route.path}"] = found
    return route_perms


def test_list_permissions_contains_all_router_codes_and_fixes_mismatches():
    _, _, owner_headers = _setup_tenant()
    resp = client.get("/api/v1/roles/permissions", headers=owner_headers)
    assert resp.status_code == 200, resp.text
    catalog_map: dict[str, list[str]] = resp.json()
    all_codes = {code for codes in catalog_map.values() for code in codes}

    for required in (
        "gst_rates:create",
        "gst_rates:read",
        "gst_rates:update",
        "gst_rates:delete",
        "invoices:create",
        "invoices:read",
        "invoices:update",
        "invoices:delete",
        "credit_notes:create",
        "credit_notes:read",
        "credit_notes:update",
        "credit_notes:delete",
        "categories:create",
        "categories:read",
        "categories:update",
        "categories:delete",
        "coupons:create",
        "coupons:read",
        "coupons:update",
        "coupons:delete",
        "whatsapp:create",
        "whatsapp:read",
        "whatsapp:update",
        "whatsapp:delete",
        "whatsapp:send",
        "store_expenses:create",
        "store_expenses:read",
        "store_expenses:update",
        "store_expenses:delete",
        "batches:create",
        "batches:read",
        "batches:update",
        "batches:delete",
        "dashboard:view",
        "dashboard:read",
    ):
        assert required in all_codes, f"Missing permission {required} in /roles/permissions"

    route_perms = _extract_route_permissions()
    for route_key, perm_tuples in route_perms.items():
        for perm_tuple in perm_tuples:
            for code in perm_tuple:
                assert code in all_codes, f"Route {route_key} requires '{code}' missing from /roles/permissions"


def test_one_to_one_module_permission_isolation_and_access():
    tenant_id, store_id, _ = _setup_tenant()

    # 1. Categories: categories:* works; products:* must NOT grant category access
    cat_headers = _create_user_headers(
        tenant_id, store_id, ["categories:create", "categories:read", "categories:update", "categories:delete"]
    )
    prod_only_headers = _create_user_headers(
        tenant_id, store_id, ["products:create", "products:read", "products:update", "products:delete"]
    )
    assert client.get("/api/v1/categories", headers=cat_headers).status_code == 200
    assert client.get("/api/v1/categories", headers=prod_only_headers).status_code == 403
    assert client.get("/api/v1/products", headers=cat_headers).status_code == 403

    # 2. Coupons: coupons:* works (including /validate & /apply); products:* and orders:create rejected
    coupon_headers = _create_user_headers(
        tenant_id, store_id, ["coupons:create", "coupons:read", "coupons:update", "coupons:delete"]
    )
    orders_only_headers = _create_user_headers(tenant_id, store_id, ["orders:create"])
    assert client.get("/api/v1/coupons", headers=coupon_headers).status_code == 200
    assert (
        client.post(
            "/api/v1/coupons/validate",
            json={"coupon_code": "MISSING10", "order_amount": 500},
            headers=coupon_headers,
        ).status_code
        != 403
    )
    assert (
        client.post(
            "/api/v1/coupons/apply",
            json={"coupon_code": "MISSING10", "order_amount": 500},
            headers=coupon_headers,
        ).status_code
        != 403
    )
    assert client.get("/api/v1/coupons", headers=prod_only_headers).status_code == 403
    assert (
        client.post(
            "/api/v1/coupons/validate",
            json={"coupon_code": "MISSING10", "order_amount": 500},
            headers=orders_only_headers,
        ).status_code
        == 403
    )

    # 3. Credit Notes: credit_notes:* works; billing:read/refund/create alone rejected
    cn_headers = _create_user_headers(
        tenant_id, store_id, ["credit_notes:create", "credit_notes:read", "credit_notes:update", "credit_notes:delete"]
    )
    billing_headers = _create_user_headers(
        tenant_id, store_id, ["billing:read", "billing:create", "billing:refund", "billing:gst_config"]
    )
    assert client.get("/api/v1/credit-notes", headers=cn_headers).status_code == 200
    assert client.get("/api/v1/credit-notes", headers=billing_headers).status_code == 403

    # 4. GST Rates: gst_rates:* works; billing:read/gst_config alone rejected
    gst_headers = _create_user_headers(
        tenant_id, store_id, ["gst_rates:create", "gst_rates:read", "gst_rates:update", "gst_rates:delete"]
    )
    assert client.get("/api/v1/gst-rates", headers=gst_headers).status_code == 200
    assert (
        client.post(
            "/api/v1/gst-rates",
            json={"hsn_code": "9988", "description": "Aligned Slab", "gst_rate": 18},
            headers=gst_headers,
        ).status_code
        in (200, 201)
    )
    assert client.get("/api/v1/gst-rates", headers=billing_headers).status_code == 403
    assert (
        client.post(
            "/api/v1/gst-rates",
            json={"hsn_code": "9989", "description": "Blocked Slab", "gst_rate": 18},
            headers=billing_headers,
        ).status_code
        == 403
    )

    # 5. Invoices: invoices:* works; billing:read/create alone rejected
    inv_headers = _create_user_headers(
        tenant_id, store_id, ["invoices:create", "invoices:read", "invoices:update", "invoices:delete"]
    )
    assert client.get("/api/v1/invoices", headers=inv_headers).status_code == 200
    assert client.get("/api/v1/invoices", headers=billing_headers).status_code == 403

    # 6. WhatsApp: whatsapp:* works; legacy stores/customers/billing/orders alone rejected
    wa_headers = _create_user_headers(
        tenant_id, store_id, ["whatsapp:create", "whatsapp:read", "whatsapp:update", "whatsapp:delete", "whatsapp:send"]
    )
    legacy_wa_headers = _create_user_headers(
        tenant_id, store_id, ["stores:read", "stores:update", "stores:create", "customers:read", "customers:create", "billing:read", "orders:create"]
    )
    assert client.get("/api/v1/whatsapp/settings", headers=wa_headers).status_code == 200
    assert client.get("/api/v1/whatsapp/logs", headers=wa_headers).status_code == 200
    assert client.get("/api/v1/whatsapp/khata/pending", headers=wa_headers).status_code == 200
    assert client.get("/api/v1/whatsapp/settings", headers=legacy_wa_headers).status_code == 403
    assert client.get("/api/v1/whatsapp/khata/pending", headers=legacy_wa_headers).status_code == 403

    # 7. Dashboard: dashboard:view and dashboard:read both grant access
    dash_view_headers = _create_user_headers(tenant_id, store_id, ["dashboard:view"])
    assert client.get("/api/v1/dashboard", headers=dash_view_headers).status_code == 200


def test_store_expenses_and_batches_granular_permissions_and_write_alias():
    tenant_id, store_id, _ = _setup_tenant()
    category_name = next(iter(VALID_EXPENSE_CATEGORIES))

    # Granular permissions from /roles/permissions must allow POST, PUT, DELETE on /store-expenses
    granular_exp_headers = _create_user_headers(
        tenant_id,
        None,
        ["store_expenses:create", "store_expenses:read", "store_expenses:update", "store_expenses:delete"],
    )
    create_res = client.post(
        "/api/v1/store-expenses",
        json={
            "store_id": store_id,
            "amount": 250,
            "category": category_name,
            "description": "Electricity bill",
            "expense_date": date.today().isoformat(),
            "payment_method": "cash",
        },
        headers=granular_exp_headers,
    )
    assert create_res.status_code == 201, create_res.text
    expense_id = create_res.json()["id"]

    update_res = client.put(
        f"/api/v1/store-expenses/{expense_id}",
        json={"description": "Updated electricity bill"},
        headers=granular_exp_headers,
    )
    assert update_res.status_code == 200, update_res.text

    del_res = client.delete(
        f"/api/v1/store-expenses/{expense_id}",
        headers=granular_exp_headers,
    )
    assert del_res.status_code == 204, del_res.text

    # Legacy broad store_expenses:write must still remain backward-compatible
    legacy_write_headers = _create_user_headers(
        tenant_id, None, ["store_expenses:write", "store_expenses:read"]
    )
    legacy_create = client.post(
        "/api/v1/store-expenses",
        json={
            "store_id": store_id,
            "amount": 150,
            "category": category_name,
            "description": "Legacy write bill",
            "expense_date": date.today().isoformat(),
            "payment_method": "cash",
        },
        headers=legacy_write_headers,
    )
    assert legacy_create.status_code == 201, legacy_create.text

    # BatchAllocationService._check_permission must accept batches:create/update/delete for BATCHES_WRITE
    db = SessionLocal()
    try:
        granular_user = SimpleNamespace(
            id=1,
            role=SimpleNamespace(name="inventory_mgr", permissions=["batches:create", "batches:read"]),
        )
        service_granular = BatchAllocationService(db, user=granular_user)
        service_granular._check_permission(permissions.BATCHES_READ)
        service_granular._check_permission(permissions.BATCHES_WRITE)

        unauth_user = SimpleNamespace(
            id=2,
            role=SimpleNamespace(name="limited", permissions=["products:read"]),
        )
        service_unauth = BatchAllocationService(db, user=unauth_user)
        try:
            service_unauth._check_permission(permissions.BATCHES_WRITE)
            assert False, "Expected ForbiddenException for missing batches permission"
        except ForbiddenException:
            pass
    finally:
        db.close()
