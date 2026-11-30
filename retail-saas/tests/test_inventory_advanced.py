from datetime import date, timedelta
from decimal import Decimal
import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.fixture
def inv_advanced_context(unique_slug):
    email = f"adv-inv-{unique_slug}@test.com"
    reg_resp = client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": "AdvInventoryTest",
            "slug": unique_slug,
            "email": email,
            "admin_name": "Adv Admin",
            "password": "testpass123",
        },
    )
    assert reg_resp.status_code in (200, 201)

    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "testpass123"},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Create Store 1
    store1 = client.post(
        "/api/v1/stores",
        json={"name": "Downtown Outlet", "code": f"DT-{unique_slug[:4]}"},
        headers=headers,
    ).json()

    # Create Store 2
    store2 = client.post(
        "/api/v1/stores",
        json={"name": "Uptown Outlet", "code": f"UT-{unique_slug[:4]}"},
        headers=headers,
    ).json()

    # Create Category
    cat_resp = client.post(
        "/api/v1/categories",
        json={"name": f"Dairy & Frozen {unique_slug[:4]}", "description": "Fresh and frozen dairy products"},
        headers=headers,
    )
    assert cat_resp.status_code == 201
    category = cat_resp.json()

    # Create Product 1
    prod1 = client.post(
        "/api/v1/products",
        json={
            "name": f"Organic Whole Milk {unique_slug[:4]}",
            "sku": f"MILK-{unique_slug[:6]}",
            "price": 60.00,
            "cost_price": 45.00,
            "category_id": category["id"],
        },
        headers=headers,
    ).json()

    # Create Product 2
    prod2 = client.post(
        "/api/v1/products",
        json={
            "name": f"Greek Yogurt {unique_slug[:4]}",
            "sku": f"YGRT-{unique_slug[:6]}",
            "price": 120.00,
            "cost_price": 80.00,
            "category_id": category["id"],
        },
        headers=headers,
    ).json()

    return {
        "headers": headers,
        "store1": store1,
        "store2": store2,
        "category": category,
        "product1": prod1,
        "product2": prod2,
    }


def test_near_expiry_api(inv_advanced_context):
    headers = inv_advanced_context["headers"]
    s1 = inv_advanced_context["store1"]["id"]
    p1 = inv_advanced_context["product1"]["id"]

    today = date.today()
    exp_15_days = (today + timedelta(days=15)).isoformat()

    # Stock in item expiring in 15 days
    client.post(
        "/api/v1/inventory/stock-in",
        json={
            "store_id": s1,
            "product_id": p1,
            "quantity": 30,
            "batch_number": "BATCH-EXP-15",
            "expiry_date": exp_15_days,
            "unit_cost": "45.00",
            "notes": "Near expiry test batch",
        },
        headers=headers,
    )

    # 1. Check with days=30 (should include our product)
    resp_30 = client.get("/api/v1/inventory/near-expiry?days=30", headers=headers)
    assert resp_30.status_code == 200
    body_30 = resp_30.json()
    assert body_30["success"] is True
    assert body_30["count"] >= 1
    matching = [item for item in body_30["data"] if item["product_id"] == p1]
    assert len(matching) == 1
    assert matching[0]["days_until_expiry"] == 15
    assert matching[0]["quantity"] == 30
    assert matching[0]["product_name"] == inv_advanced_context["product1"]["name"]

    # 2. Check with days=10 (should NOT include our product expiring in 15 days)
    resp_10 = client.get("/api/v1/inventory/near-expiry?days=10", headers=headers)
    assert resp_10.status_code == 200
    body_10 = resp_10.json()
    assert not any(item["product_id"] == p1 for item in body_10["data"])


def test_product_multi_store_availability_api(inv_advanced_context):
    headers = inv_advanced_context["headers"]
    s1 = inv_advanced_context["store1"]["id"]
    s2 = inv_advanced_context["store2"]["id"]
    p = inv_advanced_context["product1"]["id"]

    # Stock in Store 1: 50 units
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p, "quantity": 50, "unit_cost": "45.00"},
        headers=headers,
    )

    # Stock in Store 2: 75 units
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s2, "product_id": p, "quantity": 75, "unit_cost": "45.00"},
        headers=headers,
    )

    # Call multi-store API
    resp = client.get(f"/api/v1/inventory/product/{p}/stores", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["product_id"] == p
    assert data["total_stock"] == 125
    assert data["stores_count"] >= 2

    positions = {item["store_id"]: item["quantity"] for item in data["data"]}
    assert positions[s1] == 50
    assert positions[s2] == 75


def test_inventory_valuation_breakdown_api(inv_advanced_context):
    headers = inv_advanced_context["headers"]
    s1 = inv_advanced_context["store1"]["id"]
    p1 = inv_advanced_context["product1"]["id"]
    p2 = inv_advanced_context["product2"]["id"]

    # Stock in 100 units of Product 1 (cost 45, price 60)
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p1, "quantity": 100, "unit_cost": "45.00"},
        headers=headers,
    )

    # Stock in 50 units of Product 2 (cost 80, price 120)
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p2, "quantity": 50, "unit_cost": "80.00"},
        headers=headers,
    )

    # Call valuation breakdown API
    resp = client.get("/api/v1/inventory/valuation/breakdown", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    summary = data["summary"]
    # Total cost = 100*45 + 50*80 = 4500 + 4000 = 8500
    # Total retail = 100*60 + 50*120 = 6000 + 6000 = 12000
    assert Decimal(str(summary["total_cost_value"])) == Decimal("8500.00")
    assert Decimal(str(summary["total_retail_value"])) == Decimal("12000.00")
    assert Decimal(str(summary["potential_gross_profit"])) == Decimal("3500.00")
    assert summary["potential_margin_percentage"] > 0

    assert len(data["stores_breakdown"]) >= 1
    assert len(data["categories_breakdown"]) >= 1


def test_bulk_adjust_inventory_api(inv_advanced_context):
    headers = inv_advanced_context["headers"]
    s1 = inv_advanced_context["store1"]["id"]
    p1 = inv_advanced_context["product1"]["id"]
    p2 = inv_advanced_context["product2"]["id"]

    # Initial stock: Product 1 has 40, Product 2 has 20
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p1, "quantity": 40, "unit_cost": "45.00"},
        headers=headers,
    )
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p2, "quantity": 20, "unit_cost": "80.00"},
        headers=headers,
    )

    # Physical stock count audit:
    # Product 1 counted = 45 (diff +5)
    # Product 2 counted = 15 (diff -5)
    audit_payload = {
        "store_id": s1,
        "audit_reference": "AUDIT-2026-Q4",
        "items": [
            {"product_id": p1, "counted_quantity": 45, "reason": "Found extra unopened carton"},
            {"product_id": p2, "counted_quantity": 15, "reason": "Damaged goods discarded"},
        ],
    }

    adj_resp = client.post("/api/v1/inventory/bulk-adjust", json=audit_payload, headers=headers)
    assert adj_resp.status_code == 201, adj_resp.text
    adj_data = adj_resp.json()
    assert adj_data["success"] is True
    assert adj_data["total_items_processed"] == 2
    assert adj_data["adjusted_items_count"] == 2
    assert adj_data["audit_reference"] == "AUDIT-2026-Q4"

    # Verify inventory is updated
    inv1 = client.get(f"/api/v1/inventory/{p1}?store_id={s1}", headers=headers).json()
    assert inv1["quantity"] == 45

    inv2 = client.get(f"/api/v1/inventory/{p2}?store_id={s1}", headers=headers).json()
    assert inv2["quantity"] == 15

    # Extremely high stock quantity (e.g. 100000) must be rejected with 422
    high_qty_payload = {
        "store_id": s1,
        "audit_reference": "AUDIT-2026-Q4",
        "items": [
            {"product_id": p1, "counted_quantity": 100000, "reason": "Audit adjustment"},
        ],
    }
    high_resp = client.post("/api/v1/inventory/bulk-adjust", json=high_qty_payload, headers=headers)
    assert high_resp.status_code == 422
    assert "counted_quantity" in high_resp.text.lower() or "quantity" in high_resp.text.lower()

    # Placeholder reason ('string') must be rejected with 422
    placeholder_payload = {
        "store_id": s1,
        "audit_reference": "string",
        "items": [
            {"product_id": p1, "counted_quantity": 50, "reason": "string"},
        ],
    }
    ph_resp = client.post("/api/v1/inventory/bulk-adjust", json=placeholder_payload, headers=headers)
    assert ph_resp.status_code == 422


def test_enhanced_list_and_filters(inv_advanced_context):
    headers = inv_advanced_context["headers"]
    s1 = inv_advanced_context["store1"]["id"]
    s2 = inv_advanced_context["store2"]["id"]
    p1 = inv_advanced_context["product1"]["id"]

    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p1, "quantity": 80, "unit_cost": "45.00"},
        headers=headers,
    )

    # 1. Filter by store_id
    resp_s1 = client.get(f"/api/v1/inventory?store_id={s1}", headers=headers)
    assert resp_s1.status_code == 200
    items_s1 = resp_s1.json()
    assert isinstance(items_s1, list)
    assert all(item["store_id"] == s1 for item in items_s1)

    # 2. Enriched fields in InventoryResponse
    item = next(i for i in items_s1 if i["product_id"] == p1)
    assert item["product_name"] == inv_advanced_context["product1"]["name"]
    assert item["product_sku"] == inv_advanced_context["product1"]["sku"]
    assert item["store_name"] == inv_advanced_context["store1"]["name"]

    # 3. Filter by search
    resp_search = client.get("/api/v1/inventory?search=Whole+Milk", headers=headers)
    assert resp_search.status_code == 200
    search_items = resp_search.json()
    assert len(search_items) >= 1


def test_list_inventory_supplier_connectivity_and_validation(inv_advanced_context):
    import uuid
    from app.core.database import SessionLocal
    from app.models.inventory import Inventory

    headers = inv_advanced_context["headers"]
    s1 = inv_advanced_context["store1"]["id"]
    p1 = inv_advanced_context["product1"]["id"]
    p2 = inv_advanced_context["product2"]["id"]

    # Create two active suppliers + one inactive supplier
    sup1_resp = client.post(
        "/api/v1/suppliers",
        json={
            "name": "Alpha Dairy Suppliers",
            "contact_person": "Ramesh Kulkarni",
            "email": f"alpha-{uuid.uuid4().hex[:6]}@example.com",
            "phone": "9876543210",
            "address": "101 Dairy Lane, Pune",
        },
        headers=headers,
    )
    assert sup1_resp.status_code == 201, sup1_resp.text
    sup1 = sup1_resp.json()

    sup2_resp = client.post(
        "/api/v1/suppliers",
        json={
            "name": "Beta Foods Distributors",
            "contact_person": "Suresh Patil",
            "email": f"beta-{uuid.uuid4().hex[:6]}@example.com",
            "phone": "9876543211",
            "address": "202 Market Yard, Pune",
        },
        headers=headers,
    )
    assert sup2_resp.status_code == 201, sup2_resp.text
    sup2 = sup2_resp.json()

    sup_inact_resp = client.post(
        "/api/v1/suppliers",
        json={
            "name": "Inactive Test Supplier",
            "contact_person": "Old Contact",
            "email": f"inact-{uuid.uuid4().hex[:6]}@example.com",
            "phone": "9876543212",
            "address": "303 Old Road, Pune",
        },
        headers=headers,
    )
    assert sup_inact_resp.status_code == 201, sup_inact_resp.text
    sup_inact = sup_inact_resp.json()
    assert client.patch(
        f"/api/v1/suppliers/{sup_inact['id']}/status",
        json={"is_active": False},
        headers=headers,
    ).status_code in (200, 204) or client.put(
        f"/api/v1/suppliers/{sup_inact['id']}",
        json={"is_active": False},
        headers=headers,
    ).status_code in (200, 204)

    # 1. Validations on stock-in and list supplier_id / search
    assert client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p1, "quantity": 10, "supplier_id": str(sup1["id"])},
        headers=headers,
    ).status_code == 422

    assert client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p1, "quantity": 10, "supplier_id": 999999},
        headers=headers,
    ).status_code == 404

    assert client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p1, "quantity": 10, "supplier_id": sup_inact["id"]},
        headers=headers,
    ).status_code == 422

    assert client.get("/api/v1/inventory", params={"supplier_id": 0}, headers=headers).status_code == 422
    assert client.get("/api/v1/inventory", params={"supplier_id": -5}, headers=headers).status_code == 422
    assert client.get("/api/v1/inventory", params={"supplier_id": "abc"}, headers=headers).status_code == 422
    assert client.get("/api/v1/inventory", params={"supplier_id": 999999}, headers=headers).status_code == 404
    assert client.get("/api/v1/inventory", params={"search": "   "}, headers=headers).status_code == 422

    # 2. Direct stock-in with sup1 persists supplier_id on Inventory and exposes supplier_id & supplier_name in GET /inventory
    si_resp = client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p1, "quantity": 40, "supplier_id": sup1["id"], "unit_cost": "45.00"},
        headers=headers,
    )
    assert si_resp.status_code == 201, si_resp.text

    list_resp = client.get("/api/v1/inventory", headers=headers)
    assert list_resp.status_code == 200
    rows = list_resp.json()
    p1_row = next(r for r in rows if r["product_id"] == p1 and r["store_id"] == s1)
    assert p1_row["supplier_id"] == sup1["id"]
    assert p1_row["supplier_name"] == sup1["name"]

    # Filtering by sup1 returns p1; filtering by sup2 (no stock yet) returns structured empty response
    f1 = client.get("/api/v1/inventory", params={"supplier_id": sup1["id"]}, headers=headers)
    assert f1.status_code == 200
    assert len(f1.json()) == 1
    assert f1.json()[0]["product_id"] == p1

    f2_empty = client.get("/api/v1/inventory", params={"supplier_id": sup2["id"]}, headers=headers)
    assert f2_empty.status_code == 200
    assert f2_empty.json()["success"] is True
    assert f2_empty.json()["data"] == []

    # 3. Purchase Order receive links sup2 to p2 automatically, AND PO fallback resolves legacy NULL supplier_id rows
    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": sup2["id"],
            "store_id": s1,
            "items": [{"product_id": p2, "quantity": 25, "unit_cost": 80.00}],
        },
        headers=headers,
    )
    assert po_resp.status_code in (200, 201), po_resp.text
    po_id = po_resp.json()["id"]
    assert client.post(f"/api/v1/purchase-orders/{po_id}/approve", headers=headers).status_code == 200
    rec_resp = client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)
    assert rec_resp.status_code == 200, rec_resp.text

    f2_pop = client.get("/api/v1/inventory", params={"supplier_id": sup2["id"]}, headers=headers)
    assert f2_pop.status_code == 200
    f2_items = f2_pop.json()
    assert len(f2_items) == 1
    assert f2_items[0]["product_id"] == p2
    assert f2_items[0]["supplier_id"] == sup2["id"]
    assert f2_items[0]["supplier_name"] == sup2["name"]

    # Simulate legacy inventory row with supplier_id=None and verify PO fallback still resolves sup2!
    db = SessionLocal()
    try:
        inv_p2 = db.query(Inventory).filter(Inventory.store_id == s1, Inventory.product_id == p2).first()
        inv_p2.supplier_id = None
        db.commit()
    finally:
        db.close()

    fallback_resp = client.get("/api/v1/inventory", params={"supplier_id": sup2["id"]}, headers=headers)
    assert fallback_resp.status_code == 200
    fb_items = fallback_resp.json()
    assert len(fb_items) == 1
    assert fb_items[0]["product_id"] == p2
    assert fb_items[0]["supplier_id"] == sup2["id"]
    assert fb_items[0]["supplier_name"] == sup2["name"]


def test_list_inventory_stock_status_and_grouping(inv_advanced_context):
    from app.core.database import SessionLocal
    from app.models.inventory import Inventory

    headers = inv_advanced_context["headers"]
    s1 = inv_advanced_context["store1"]["id"]
    s2 = inv_advanced_context["store2"]["id"]
    p1 = inv_advanced_context["product1"]["id"]
    p2 = inv_advanced_context["product2"]["id"]

    # Create 3 inventory positions: in_stock (> threshold), low_stock (0 < qty <= threshold), out_of_stock (= 0)
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p1, "quantity": 50, "unit_cost": "45.00"},
        headers=headers,
    )
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s1, "product_id": p2, "quantity": 3, "unit_cost": "80.00"},
        headers=headers,
    )
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": s2, "product_id": p1, "quantity": 5, "unit_cost": "45.00"},
        headers=headers,
    )
    client.post(
        "/api/v1/inventory/stock-out",
        json={"store_id": s2, "product_id": p1, "quantity": 5, "notes": "Depleted stock test"},
        headers=headers,
    )

    db = SessionLocal()
    try:
        for inv_row in db.query(Inventory).filter(Inventory.store_id.in_([s1, s2])).all():
            inv_row.min_stock_level = 10
        db.commit()
    finally:
        db.close()

    # 1. Default list includes computed stock_status, stock_status_label, availability_label
    list_resp = client.get("/api/v1/inventory", headers=headers)
    assert list_resp.status_code == 200
    rows = list_resp.json()

    in_row = next(r for r in rows if r["store_id"] == s1 and r["product_id"] == p1)
    assert in_row["stock_status"] == "in_stock"
    assert in_row["stock_status_label"] == "In Stock"
    assert in_row["availability_label"] == "Available"

    low_row = next(r for r in rows if r["store_id"] == s1 and r["product_id"] == p2)
    assert low_row["stock_status"] == "low_stock"
    assert low_row["stock_status_label"] == "Low Stock"
    assert low_row["availability_label"] == "Running Low"

    out_row = next(r for r in rows if r["store_id"] == s2 and r["product_id"] == p1)
    assert out_row["stock_status"] == "out_of_stock"
    assert out_row["stock_status_label"] == "Out of Stock"
    assert out_row["availability_label"] == "Unavailable"

    # 2. Filter by stock_status
    f_low = client.get("/api/v1/inventory?stock_status=low_stock", headers=headers)
    assert f_low.status_code == 200
    assert all(r["stock_status"] == "low_stock" for r in f_low.json())

    # 3. Grouped response by status
    grp_resp = client.get("/api/v1/inventory?group_by_status=true", headers=headers)
    assert grp_resp.status_code == 200
    grp = grp_resp.json()
    assert grp["summary"]["in_stock_count"] >= 1
    assert grp["summary"]["low_stock_count"] >= 1
    assert grp["summary"]["out_of_stock_count"] >= 1
    assert all(r["stock_status"] == "in_stock" for r in grp["in_stock"])
    assert all(r["stock_status"] == "low_stock" for r in grp["low_stock"])
    assert all(r["stock_status"] == "out_of_stock" for r in grp["out_of_stock"])


