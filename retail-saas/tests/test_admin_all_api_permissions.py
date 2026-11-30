from decimal import Decimal
import uuid

from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.customer import Customer
from app.models.role import Role
from app.models.user import User

client = TestClient(app)


def _setup_admin_and_cashier():
    uid = uuid.uuid4().hex[:8]
    slug = f"adm-{uid}"
    email = f"admin-{uid}@test.com"
    reg = client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Admin Store {uid}",
            "slug": slug,
            "email": email,
            "admin_name": "Main Admin",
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
    admin_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    store_resp = client.post(
        "/api/v1/stores",
        json={"name": f"Main Branch {uid}", "code": f"MB{uid[:4].upper()}"},
        headers=admin_headers,
    )
    assert store_resp.status_code == 201, store_resp.text
    store = store_resp.json()

    prod_resp = client.post(
        "/api/v1/products",
        json={
            "name": "Storefront Tea 250g",
            "sku": f"SFTEA-{uid.upper()}",
            "selling_price": "120.00",
            "cost_price": "80.00",
            "mrp": "140.00",
            "gst_rate": "5.00",
            "store_id": store["id"],
            "opening_stock": 20,
        },
        headers=admin_headers,
    )
    assert prod_resp.status_code == 201, prod_resp.text
    product = prod_resp.json()

    # Create a non-admin staff user (should still be blocked on /storefront/*)
    db = SessionLocal()
    try:
        staff_role = Role(
            tenant_id=tenant_id,
            name=f"cashier_{uid}",
            permissions=["billing:read", "products:read"],
            is_system=False,
        )
        db.add(staff_role)
        db.flush()

        staff_email = f"cashier-{uid}@test.com"
        staff_user = User(
            tenant_id=tenant_id,
            store_id=store["id"],
            role_id=staff_role.id,
            email=staff_email,
            password_hash=get_password_hash("Password123!"),
            full_name="Branch Cashier",
            is_active=True,
            is_deleted=False,
        )
        db.add(staff_user)
        db.commit()
    finally:
        db.close()

    staff_login = client.post(
        "/api/v1/auth/login",
        json={"email": staff_email, "password": "Password123!"},
    )
    assert staff_login.status_code == 200, staff_login.text
    staff_headers = {"Authorization": f"Bearer {staff_login.json()['access_token']}"}

    return {
        "uid": uid,
        "tenant_id": tenant_id,
        "store": store,
        "product": product,
        "admin_headers": admin_headers,
        "staff_headers": staff_headers,
    }


def test_admin_can_access_storefront_and_all_management_apis():
    ctx = _setup_admin_and_cashier()
    headers = ctx["admin_headers"]
    staff_headers = ctx["staff_headers"]
    prod_id = ctx["product"]["id"]
    store_id = ctx["store"]["id"]

    # 1. Admin accesses storefront cart & catalog even with zero pre-existing customers
    cat_resp = client.get("/api/v1/storefront/categories", headers=headers)
    assert cat_resp.status_code == 200, cat_resp.text

    prod_resp = client.get(f"/api/v1/storefront/products?store_id={store_id}", headers=headers)
    assert prod_resp.status_code == 200, prod_resp.text
    assert any(p["id"] == prod_id for p in prod_resp.json()["items"])

    cart_resp = client.get("/api/v1/storefront/cart", headers=headers)
    assert cart_resp.status_code == 200, cart_resp.text

    # 2. Admin adds item to storefront cart and checks out
    add_resp = client.post(
        "/api/v1/storefront/cart/items",
        json={"product_id": prod_id, "quantity": 2},
        headers=headers,
    )
    assert add_resp.status_code == 200, add_resp.text
    assert add_resp.json()["total_items"] == 2
    assert Decimal(str(add_resp.json()["subtotal"])) == Decimal("240.00")

    checkout_resp = client.post(
        "/api/v1/storefront/checkout",
        json={"store_id": store_id, "delivery_type": "delivery", "payment_method": "cod"},
        headers=headers,
    )
    assert checkout_resp.status_code == 201, checkout_resp.text
    order_id = checkout_resp.json()["order_id"]

    orders_resp = client.get("/api/v1/storefront/my-orders", headers=headers)
    assert orders_resp.status_code == 200, orders_resp.text
    assert any(o["id"] == order_id for o in orders_resp.json()["items"])

    profile_resp = client.get("/api/v1/storefront/profile", headers=headers)
    assert profile_resp.status_code == 200, profile_resp.text

    # 3. Admin can impersonate/test a specific customer via ?customer_id=
    cust_phone = f"9876{int(ctx['uid'][:6], 16) % 890000 + 101234:06d}"
    cust_resp = client.post(
        "/api/v1/customers",
        json={
            "name": "Targeted Customer",
            "phone": cust_phone,
            "address": "FC Road, Pune",
            "credit_limit": "500.00",
        },
        headers=headers,
    )
    assert cust_resp.status_code in (200, 201), cust_resp.text
    target_cust_id = cust_resp.json()["id"]

    cust_orders = client.get(
        f"/api/v1/storefront/my-orders?customer_id={target_cust_id}",
        headers=headers,
    )
    assert cust_orders.status_code == 200, cust_orders.text
    assert cust_orders.json()["items"] == []

    cust_token = create_access_token(
        {
            "sub": str(target_cust_id),
            "tenant_id": ctx["tenant_id"],
            "role": "customer",
            "customer_id": target_cust_id,
            "phone": cust_phone,
        }
    )
    cust_headers = {"Authorization": f"Bearer {cust_token}"}
    assert client.get("/api/v1/storefront/cart", headers=cust_headers).status_code == 200
    assert client.get("/api/v1/stores", headers=cust_headers).status_code == 403

    # 4. Non-admin staff/cashier is still denied access to customer storefront
    assert client.get("/api/v1/storefront/cart", headers=staff_headers).status_code == 403
    assert client.get("/api/v1/storefront/my-orders", headers=staff_headers).status_code == 403

    # 5. Admin accesses settings, multi-store reports, ecommerce, and stores endpoints cleanly
    assert client.get("/api/v1/document-settings", headers=headers).status_code == 200
    assert client.get("/api/v1/multi-store/revenue-comparison", headers=headers).status_code == 200
    assert client.get("/api/v1/ecommerce/dashboard", headers=headers).status_code == 200


def test_admin_storefront_cross_tenant_customer_id_blocked():
    t1 = _setup_admin_and_cashier()
    t2 = _setup_admin_and_cashier()

    cust_phone = f"9811{int(t2['uid'][:6], 16) % 890000 + 101234:06d}"
    c_resp = client.post(
        "/api/v1/customers",
        json={
            "name": "Other Tenant Cust",
            "phone": cust_phone,
            "address": "MG Road, Pune",
            "credit_limit": "0.00",
        },
        headers=t2["admin_headers"],
    )
    assert c_resp.status_code in (200, 201), c_resp.text
    other_cid = c_resp.json()["id"]

    # Admin of tenant 1 cannot view tenant 2 customer cart via customer_id
    res = client.get(
        f"/api/v1/storefront/cart?customer_id={other_cid}",
        headers=t1["admin_headers"],
    )
    assert res.status_code == 404
