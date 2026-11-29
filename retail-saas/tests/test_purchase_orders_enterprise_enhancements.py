from decimal import Decimal
import uuid
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import SessionLocal
from app.models.inventory import Inventory
from app.models.product import Product
from app.models.store import Store
from app.models.supplier import Supplier
from app.models.user import User
from app.models.warehouse import Warehouse

client = TestClient(app)


def create_tenant_session(prefix: str):
    slug = f"{prefix}-{uuid.uuid4().hex[:8]}"
    email = f"user-{slug}@example.com"
    reg = client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Tenant {slug}",
            "slug": slug,
            "email": email,
            "admin_name": "Admin",
            "password": "Password123!",
        },
    )
    assert reg.status_code in (200, 201), reg.text
    login = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    db = SessionLocal()
    user = db.query(User).filter(User.email == email).first()
    tenant_id = user.tenant_id

    # Create Store
    store = Store(
        tenant_id=tenant_id,
        name=f"Store-{uuid.uuid4().hex[:4]}",
        address="Commercial Complex 404",
        is_active=True,
        is_main=True,
    )
    db.add(store)
    db.commit()
    db.refresh(store)

    # Create Warehouse
    warehouse = Warehouse(
        tenant_id=tenant_id,
        name=f"Warehouse-{uuid.uuid4().hex[:4]}",
        code=f"WH-{uuid.uuid4().hex[:6].upper()}",
        address="Logistics Park Sector 9",
        is_active=True,
    )
    db.add(warehouse)
    db.commit()
    db.refresh(warehouse)

    # Create Supplier
    supplier = Supplier(
        tenant_id=tenant_id,
        name=f"Metro Suppliers {uuid.uuid4().hex[:4]}",
        contact_person="Ramesh Patel",
        email=f"metro-{uuid.uuid4().hex[:6]}@example.com",
        phone="9823112233",
        gstin="27ABCDE1234F1Z5",
        is_active=True,
    )
    db.add(supplier)
    db.commit()
    db.refresh(supplier)

    # Create Products
    prod1 = Product(
        tenant_id=tenant_id,
        name=f"Flour 10kg-{uuid.uuid4().hex[:4]}",
        sku=f"SKU-FLOUR-{uuid.uuid4().hex[:6].upper()}",
        price=Decimal("450.00"),
        cost_price=Decimal("350.00"),
        is_active=True,
    )
    prod2 = Product(
        tenant_id=tenant_id,
        name=f"Sugar 5kg-{uuid.uuid4().hex[:4]}",
        sku=f"SKU-SUGAR-{uuid.uuid4().hex[:6].upper()}",
        price=Decimal("250.00"),
        cost_price=Decimal("180.00"),
        is_active=True,
    )
    db.add_all([prod1, prod2])
    db.commit()
    db.refresh(prod1)
    db.refresh(prod2)

    data = {
        "headers": headers,
        "tenant_id": tenant_id,
        "store_id": store.id,
        "warehouse_id": warehouse.id,
        "supplier_id": supplier.id,
        "product_1_id": prod1.id,
        "product_2_id": prod2.id,
    }
    db.close()
    return data


@pytest.fixture
def tenant_fixture():
    return create_tenant_session("po-ent")


def test_po_create_with_warehouse_taxes_and_discounts(tenant_fixture):
    headers = tenant_fixture["headers"]
    warehouse_id = tenant_fixture["warehouse_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]
    p2 = tenant_fixture["product_2_id"]

    create_payload = {
        "supplier_id": supplier_id,
        "warehouse_id": warehouse_id,
        "invoice_number": f"INV-DC-{uuid.uuid4().hex[:6].upper()}",
        "notes": "Procurement for Central Warehouse",
        "discount_amount": 50.00,
        "shipping_charges": 100.00,
        "items": [
            {
                "product_id": p1,
                "quantity": 10,
                "unit_cost": 300.00,
                "tax_rate": 5.00,
                "hsn_code": "100630",
                "unit_of_measure": "bag",
            },
            {
                "product_id": p2,
                "quantity": 5,
                "unit_cost": 200.00,
                "tax_rate": 18.00,
                "hsn_code": "170199",
                "unit_of_measure": "bag",
            },
        ],
    }

    resp = client.post("/api/v1/purchase-orders", json=create_payload, headers=headers)
    assert resp.status_code == 201, resp.text
    po = resp.json()

    assert po["status"] == "draft"
    assert po["warehouse_id"] == warehouse_id
    assert po["warehouse_name"] is not None
    assert po["supplier_name"] is not None
    assert po["created_by_name"] is not None

    # Line 1: 10 * 300 = 3000 + 5% (150) = 3150
    # Line 2: 5 * 200 = 1000 + 18% (180) = 1180
    # Subtotal = 4000
    # Total Tax = 330
    # Discount = 50, Shipping = 100
    # Total Amount = 4000 + 330 + 100 - 50 = 4380.00
    assert Decimal(str(po["subtotal"])) == Decimal("4000.00")
    assert Decimal(str(po["tax_amount"])) == Decimal("330.00")
    assert Decimal(str(po["total_amount"])) == Decimal("4380.00")
    assert po["total_quantity"] == 15
    assert po["remaining_quantity"] == 15
    assert po["total_received_quantity"] == 0

    for itm in po["items"]:
        assert "purchase_order_id" in itm
        assert "po_id" not in itm
        assert "unit_cost" in itm
        assert "unit_price" not in itm
        assert "total_cost" in itm
        assert "total" not in itm


def test_po_list_with_search_filters_and_pagination_headers(tenant_fixture):
    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    inv_code = f"SEARCH-{uuid.uuid4().hex[:6].upper()}"

    resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "invoice_number": inv_code,
            "items": [{"product_id": p1, "quantity": 8, "unit_cost": 120.00}],
        },
        headers=headers,
    )
    assert resp.status_code == 201
    po_id = resp.json()["id"]

    # 1. Search by invoice code
    search_resp = client.get(f"/api/v1/purchase-orders?search={inv_code}", headers=headers)
    assert search_resp.status_code == 200
    assert "X-Total-Count" in search_resp.headers
    results = search_resp.json()
    assert len(results) == 1
    assert results[0]["id"] == po_id

    # 2. Filter by status 'draft'
    status_resp = client.get("/api/v1/purchase-orders?status=draft", headers=headers)
    assert status_resp.status_code == 200
    assert all(o["status"] == "draft" for o in status_resp.json())

    # 3. Filter by non-existent status
    empty_resp = client.get("/api/v1/purchase-orders?status=cancelled", headers=headers)
    assert empty_resp.status_code == 200
    assert len(empty_resp.json()) == 0


def test_po_update_draft_items_and_rejection_of_non_draft_updates(tenant_fixture):
    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]
    p2 = tenant_fixture["product_2_id"]

    resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": p1, "quantity": 10, "unit_cost": 100.00}],
        },
        headers=headers,
    )
    assert resp.status_code == 201
    po = resp.json()
    po_id = po["id"]
    assert po["total_amount"] == "1000.00"

    # 1. Update items in draft PO
    update_resp = client.patch(
        f"/api/v1/purchase-orders/{po_id}",
        json={
            "notes": "Updated quantities after vendor confirmation",
            "items": [
                {"product_id": p1, "quantity": 5, "unit_cost": 100.00},
                {"product_id": p2, "quantity": 10, "unit_cost": 150.00},
            ],
        },
        headers=headers,
    )
    assert update_resp.status_code == 200, update_resp.text
    updated = update_resp.json()
    assert len(updated["items"]) == 2
    # 5 * 100 + 10 * 150 = 2000.00
    assert Decimal(str(updated["total_amount"])) == Decimal("2000.00")
    assert updated["total_quantity"] == 15

    # 2. Approve the PO
    app_resp = client.post(f"/api/v1/purchase-orders/{po_id}/approve", json={"notes": "Order approved"}, headers=headers)
    assert app_resp.status_code == 200
    assert app_resp.json()["status"] == "approved"
    assert app_resp.json()["approved_by_name"] is not None

    # 3. Attempting to update approved PO must return 409 Conflict (not misleading 404!)
    patch_blocked = client.patch(f"/api/v1/purchase-orders/{po_id}", json={"notes": "Should fail"}, headers=headers)
    assert patch_blocked.status_code == 409, f"Expected 409 Conflict, got {patch_blocked.status_code}: {patch_blocked.text}"


def test_purchase_order_update_schema_has_no_root_tax_rate():
    """Verify that tax_rate is removed from PurchaseOrderUpdate schema (not in request body of PATCH /purchase-orders/{id})."""
    from app.schemas.purchase_order import PurchaseOrderUpdate
    assert "tax_rate" not in PurchaseOrderUpdate.model_fields, "Root tax_rate should not exist in PurchaseOrderUpdate"

    # Verify OpenAPI documentation
    schema_res = client.get("/api/v1/openapi.json")
    assert schema_res.status_code == 200
    openapi = schema_res.json()
    schemas = openapi.get("components", {}).get("schemas", {})
    po_update_schema = schemas.get("PurchaseOrderUpdate", {})
    assert "tax_rate" not in po_update_schema.get("properties", {}), (
        "tax_rate must not be present in PurchaseOrderUpdate request body schema"
    )


def test_po_approval_cancellation_and_delete_protection(tenant_fixture):
    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    # 1. Create draft PO
    create_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": p1, "quantity": 10, "unit_cost": 50.00}],
        },
        headers=headers,
    )
    po_id = create_resp.json()["id"]

    # 2. Approve PO
    app_resp = client.post(f"/api/v1/purchase-orders/{po_id}/approve", json={"notes": "PO Approved by Manager"}, headers=headers)
    assert app_resp.status_code == 200
    assert app_resp.json()["status"] == "approved"

    # 3. Deleting approved PO must return 409 Conflict
    del_resp = client.delete(f"/api/v1/purchase-orders/{po_id}", headers=headers)
    assert del_resp.status_code == 409, f"Expected 409, got {del_resp.status_code}: {del_resp.text}"

    # 4. Cancel PO with reason
    cancel_resp = client.post(
        f"/api/v1/purchase-orders/{po_id}/cancel",
        json={"reason": "Supplier out of raw materials for next 3 months"},
        headers=headers,
    )
    assert cancel_resp.status_code == 200
    cancelled = cancel_resp.json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancellation_reason"] == "Supplier out of raw materials for next 3 months"

    # 5. Cancelled PO cannot be received
    rec_blocked = client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)
    assert rec_blocked.status_code == 409


def test_po_partial_receiving_and_no_stock_duplication(tenant_fixture):
    headers = tenant_fixture["headers"]
    tenant_id = tenant_fixture["tenant_id"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    # 1. Create PO for 40 units
    create_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": p1, "quantity": 40, "unit_cost": 250.00}],
        },
        headers=headers,
    )
    assert create_resp.status_code == 201
    po_id = create_resp.json()["id"]

    # 2. Partial receive: 15 units
    rec1_resp = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={
            "remarks": "First delivery: 15 units",
            "items": [{"product_id": p1, "quantity": 15}],
        },
        headers=headers,
    )
    assert rec1_resp.status_code == 200, rec1_resp.text
    po1 = rec1_resp.json()
    assert po1["status"] == "partially_received"
    assert po1["total_received_quantity"] == 15
    assert po1["remaining_quantity"] == 25

    # Check store inventory is exactly 15
    db = SessionLocal()
    inv1 = db.query(Inventory).filter(
        Inventory.tenant_id == tenant_id,
        Inventory.store_id == store_id,
        Inventory.product_id == p1,
    ).first()
    assert inv1 is not None
    assert inv1.quantity == Decimal("15.0000")
    db.close()

    # 3. Receive remaining units (without specifying item list -> should inward remaining 25, NOT all 40!)
    rec2_resp = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={"remarks": "Second and final delivery for remaining balance"},
        headers=headers,
    )
    assert rec2_resp.status_code == 200, rec2_resp.text
    po2 = rec2_resp.json()
    assert po2["status"] == "received"
    assert po2["total_received_quantity"] == 40
    assert po2["remaining_quantity"] == 0

    # Verify inventory is exactly 40 (preventing the critical 15 + 40 = 55 duplicate bug!)
    db = SessionLocal()
    inv2 = db.query(Inventory).filter(
        Inventory.tenant_id == tenant_id,
        Inventory.store_id == store_id,
        Inventory.product_id == p1,
    ).first()
    assert inv2.quantity == Decimal("40.0000"), f"Expected 40, got {inv2.quantity}"
    db.close()

    # 4. State Machine Validation: Attempting to revert received PO to draft or cancelled must fail with 409
    revert_resp = client.patch(
        f"/api/v1/purchase-orders/{po_id}/status",
        json={"status": "draft"},
        headers=headers,
    )
    assert revert_resp.status_code == 409, f"Expected 409, got {revert_resp.status_code}: {revert_resp.text}"


def test_po_stats(tenant_fixture):
    headers = tenant_fixture["headers"]
    supplier_id = tenant_fixture["supplier_id"]
    store_id = tenant_fixture["store_id"]
    p1 = tenant_fixture["product_1_id"]

    # Create a PO to ensure data exists
    client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": p1, "quantity": 10, "unit_cost": 100.00}],
        },
        headers=headers,
    )

    # 1. Stats endpoint works
    stats_resp = client.get("/api/v1/purchase-orders/stats", headers=headers)
    assert stats_resp.status_code == 200
    stats = stats_resp.json()
    assert "total_orders" in stats
    assert "draft_orders" in stats
    assert "total_order_value" in stats
    assert stats["total_orders"] >= 1

    # 2. Verify /dashboard and /export are removed
    routes = [getattr(r, "path", "") for r in app.routes]
    assert "/api/v1/purchase-orders/dashboard" not in routes
    assert "/api/v1/purchase-orders/export" not in routes


def test_po_get_linked_grns(tenant_fixture):
    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    # 1. Create PO
    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": p1, "quantity": 20, "unit_cost": 100.00}],
        },
        headers=headers,
    )
    po_id = po_resp.json()["id"]

    # 2. Create GRN against PO
    grn_resp = client.post(
        "/api/v1/grn",
        json={
            "purchase_order_id": po_id,
            "remarks": "Receiving against PO",
        },
        headers=headers,
    )
    assert grn_resp.status_code == 201

    # 3. GET /api/v1/purchase-orders/{id}/grns
    linked_resp = client.get(f"/api/v1/purchase-orders/{po_id}/grns", headers=headers)
    assert linked_resp.status_code == 200
    grns = linked_resp.json()
    assert len(grns) == 1
    assert grns[0]["purchase_order_id"] == po_id



def test_purchase_order_discount_exceeding_subtotal_rejected(tenant_fixture):
    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    # 1. Discount amount greater than subtotal on create must be rejected (subtotal = 1 * 50 = 50, discount = 100)
    invalid_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "discount_amount": 100.00,
            "shipping_charges": 20.00,
            "items": [{"product_id": p1, "quantity": 1, "unit_cost": 50.00}],
        },
        headers=headers,
    )
    assert invalid_resp.status_code in (400, 409, 422), f"Expected 400/409/422, got {invalid_resp.status_code}: {invalid_resp.text}"
    assert "cannot exceed" in invalid_resp.text.lower()

    # 2. Valid discount amount <= subtotal must be accepted (subtotal = 50, discount = 20)
    valid_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "discount_amount": 20.00,
            "shipping_charges": 10.00,
            "items": [{"product_id": p1, "quantity": 1, "unit_cost": 50.00}],
        },
        headers=headers,
    )
    assert valid_resp.status_code == 201
    po_data = valid_resp.json()
    po_id = po_data["id"]
    assert float(po_data["discount_amount"]) == 20.00
    assert float(po_data["subtotal"]) == 50.00
    assert float(po_data["total_amount"]) == 40.00  # 50 - 20 + 10
    assert len(po_data["items"]) >= 1
    item = po_data["items"][0]
    assert "purchase_order_id" in item
    assert "po_id" not in item, "po_id should not be duplicated in response item"
    assert item["purchase_order_id"] == po_id

    # 3. Patching discount greater than subtotal must be rejected (subtotal = 50, patch discount = 90)
    patch_invalid = client.patch(
        f"/api/v1/purchase-orders/{po_id}",
        json={"discount_amount": 90.00},
        headers=headers,
    )
    assert patch_invalid.status_code in (400, 409, 422), f"Expected 400/409/422, got {patch_invalid.status_code}: {patch_invalid.text}"
    assert "cannot exceed" in patch_invalid.text.lower()



def test_purchase_order_hsn_code_validation(tenant_fixture):
    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    # 1. Reject invalid HSN codes: placeholders, non-digits, wrong lengths, repeated digits
    bad_hsn_codes = ["string", "test", "dummy", "null", "abcd", "12", "123", "12345", "1234567", "123456789", "0000", "111111"]
    for bad_hsn in bad_hsn_codes:
        resp = client.post(
            "/api/v1/purchase-orders",
            json={
                "supplier_id": supplier_id,
                "store_id": store_id,
                "items": [{"product_id": p1, "quantity": 1, "unit_cost": 50.00, "hsn_code": bad_hsn}],
            },
            headers=headers,
        )
        assert resp.status_code == 422, f"Expected 422 for invalid HSN '{bad_hsn}', got {resp.status_code}"
        assert "hsn" in resp.text.lower()

    # 2. Accept valid HSN codes (4, 6, 8 digits)
    p2 = tenant_fixture["product_2_id"]
    test_cases = [
        ("6109", [{"product_id": p1, "quantity": 1, "unit_cost": 50.00, "hsn_code": "6109"}]),
        ("100630", [{"product_id": p2, "quantity": 1, "unit_cost": 50.00, "hsn_code": "100630"}]),
        ("85171200", [{"product_id": p1, "quantity": 1, "unit_cost": 50.00, "hsn_code": "85171200"}, {"product_id": p2, "quantity": 1, "unit_cost": 50.00, "hsn_code": "85171200"}]),
    ]
    for good_hsn, items_payload in test_cases:
        resp = client.post(
            "/api/v1/purchase-orders",
            json={
                "supplier_id": supplier_id,
                "store_id": store_id,
                "invoice_number": f"INV-HSN-{uuid.uuid4().hex[:6].upper()}",
                "items": items_payload,
            },
            headers=headers,
        )
        assert resp.status_code == 201, f"Expected 201 for valid HSN '{good_hsn}', got {resp.status_code}: {resp.text}"
        assert resp.json()["items"][0]["hsn_code"] == good_hsn



def test_purchase_order_tax_rate_validation(tenant_fixture):
    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    # 1. Create a draft PO with 0 tax
    create_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "invoice_number": f"INV-TAX-{uuid.uuid4().hex[:6].upper()}",
            "items": [{"product_id": p1, "quantity": 2, "unit_cost": 100.00, "tax_rate": 0.00}],
        },
        headers=headers,
    )
    assert create_resp.status_code == 201, create_resp.text
    po_id = create_resp.json()["id"]

    # 2. PATCH with invalid item-level tax rates (100, -5, 50, 99.99) must be rejected with 422
    for bad_rate in [100, -5, 50, 99.99]:
        patch_resp = client.patch(
            f"/api/v1/purchase-orders/{po_id}",
            json={"items": [{"product_id": p1, "quantity": 2, "unit_cost": 100.00, "tax_rate": bad_rate}]},
            headers=headers,
        )
        assert patch_resp.status_code == 422, f"Expected 422 for tax_rate={bad_rate}, got {patch_resp.status_code}: {patch_resp.text}"
        assert "tax" in patch_resp.text.lower()

    # 3. PATCH with valid item-level tax rate (18%) must succeed and update tax_amount (2 * 100 = 200 * 18% = 36.00)
    patch_valid = client.patch(
        f"/api/v1/purchase-orders/{po_id}",
        json={"items": [{"product_id": p1, "quantity": 2, "unit_cost": 100.00, "tax_rate": 18.00}]},
        headers=headers,
    )
    assert patch_valid.status_code == 200, patch_valid.text
    po_updated = patch_valid.json()
    assert Decimal(str(po_updated["tax_amount"])) == Decimal("36.00")
    assert Decimal(str(po_updated["total_amount"])) == Decimal("236.00")
    assert Decimal(str(po_updated["items"][0]["tax_rate"])) == Decimal("18.00")

    # 4. Item-level invalid tax rate on create must also be rejected with 422
    invalid_item_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": p1, "quantity": 1, "unit_cost": 50.00, "tax_rate": 100}],
        },
        headers=headers,
    )
    assert invalid_item_resp.status_code == 422, f"Expected 422, got {invalid_item_resp.status_code}: {invalid_item_resp.text}"
    assert "tax rate" in invalid_item_resp.text.lower()



def test_purchase_order_pdf_preview_and_download_modes(tenant_fixture):
    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    create_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "invoice_number": f"INV-PREV-{uuid.uuid4().hex[:6].upper()}",
            "items": [{"product_id": p1, "quantity": 1, "unit_cost": 50.00, "tax_rate": 5.00}],
        },
        headers=headers,
    )
    assert create_resp.status_code == 201, create_resp.text
    po_id = create_resp.json()["id"]

    # 1. Default (when no mode is passed or '--' selected): returns visual inline preview
    resp_default = client.get(
        f"/api/v1/purchase-orders/{po_id}/pdf",
        headers=headers,
    )
    assert resp_default.status_code == 200, resp_default.text
    assert resp_default.headers["content-type"] in ("image/png", "application/pdf")
    assert "inline" in resp_default.headers.get("content-disposition", "")

    # 2. mode=preview: returns visual preview
    resp_prev = client.get(
        f"/api/v1/purchase-orders/{po_id}/pdf?mode=preview",
        headers=headers,
    )
    assert resp_prev.status_code == 200
    assert "inline" in resp_prev.headers.get("content-disposition", "")

    # 3. mode=download: returns application/pdf attachment
    resp_dl = client.get(
        f"/api/v1/purchase-orders/{po_id}/pdf?mode=download",
        headers=headers,
    )
    assert resp_dl.status_code == 200
    assert resp_dl.headers["content-type"] == "application/pdf"
    assert "attachment" in resp_dl.headers.get("content-disposition", "")


def test_purchase_order_export_csv_excel_formatting_and_validation(tenant_fixture):
    import csv
    import io
    import openpyxl

    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    # Create a PO with shipping charges and discount (matching real-world subtotal + shipping scenario)
    create_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "invoice_number": f"INV-EXP-{uuid.uuid4().hex[:6].upper()}",
            "shipping_charges": 190.00,
            "discount_amount": 0.00,
            "items": [{"product_id": p1, "quantity": 1, "unit_cost": 10000.00, "tax_rate": 0.00}],
        },
        headers=headers,
    )
    assert create_resp.status_code == 201, create_resp.text
    po = create_resp.json()
    po_id = po["id"]
    assert Decimal(str(po["total_amount"])) == Decimal("10190.00")

    # 1. Validation checks on path & query parameters
    for bad_id in (0, -5):
        r_bad_id = client.get(f"/api/v1/purchase-orders/{bad_id}/pdf", headers=headers)
        assert r_bad_id.status_code == 422, r_bad_id.text

    r_bad_fmt = client.get(f"/api/v1/purchase-orders/{po_id}/pdf?format=xml", headers=headers)
    assert r_bad_fmt.status_code == 422, r_bad_fmt.text

    r_bad_mode = client.get(f"/api/v1/purchase-orders/{po_id}/pdf?mode=invalid", headers=headers)
    assert r_bad_mode.status_code == 422, r_bad_mode.text

    r_missing = client.get("/api/v1/purchase-orders/999999/pdf?format=csv", headers=headers)
    assert r_missing.status_code == 404, r_missing.text

    # 2. CSV download: UTF-8 BOM, attachment disposition, complete summary breakdown
    r_csv_dl = client.get(f"/api/v1/purchase-orders/{po_id}/pdf?format=csv&mode=download", headers=headers)
    assert r_csv_dl.status_code == 200, r_csv_dl.text
    assert r_csv_dl.content.startswith(b"\xef\xbb\xbf")
    assert "text/csv" in r_csv_dl.headers["content-type"]
    assert "attachment" in r_csv_dl.headers["content-disposition"]
    assert r_csv_dl.headers.get("x-content-type-options") == "nosniff"

    decoded_csv = r_csv_dl.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(decoded_csv)))
    flat_text = "\n".join(",".join(r) for r in rows)
    assert "PURCHASE ORDER" in flat_text
    assert "LINE ITEMS" in flat_text
    assert "ORDER SUMMARY" in flat_text
    assert "Shipping Charges (INR),190.00" in flat_text
    assert "Grand Total (INR),10190.00" in flat_text

    # 3. CSV preview: inline disposition
    r_csv_prev = client.get(f"/api/v1/purchase-orders/{po_id}/pdf?format=csv&mode=preview", headers=headers)
    assert r_csv_prev.status_code == 200
    assert "inline" in r_csv_prev.headers["content-disposition"]

    # 4. Excel export: highlighted headings, styled header fill, borders, complete summary
    r_xlsx = client.get(f"/api/v1/purchase-orders/{po_id}/pdf?format=excel&mode=download", headers=headers)
    assert r_xlsx.status_code == 200, r_xlsx.text
    assert "attachment" in r_xlsx.headers["content-disposition"]
    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
    ws = wb.active

    assert ws["A1"].value == "PURCHASE ORDER"
    assert ws["A1"].fill.start_color.rgb.endswith("6D28D9")
    assert ws["A1"].font.bold is True

    # Locate the LINE ITEMS column header row and verify purple highlight + white bold text
    hdr_row_idx = None
    for row_cells in ws.iter_rows(min_row=1, max_row=ws.max_row):
        if row_cells[0].value == "S.No":
            hdr_row_idx = row_cells[0].row
            break
    assert hdr_row_idx is not None
    for col_idx in range(1, 10):
        c = ws.cell(row=hdr_row_idx, column=col_idx)
        assert c.fill.start_color.rgb.endswith("6D28D9")
        assert c.font.bold is True
        assert c.font.color.rgb.endswith("FFFFFF")

    # Verify Grand Total row is highlighted and equals 10190.00
    grand_row_idx = None
    for r_idx in range(hdr_row_idx + 1, ws.max_row + 1):
        if ws.cell(row=r_idx, column=7).value == "Grand Total (INR)":
            grand_row_idx = r_idx
            break
    assert grand_row_idx is not None
    assert ws.cell(row=grand_row_idx, column=9).value == 10190.0
    assert ws.cell(row=grand_row_idx, column=9).fill.start_color.rgb.endswith("EDE9FE")
    assert ws.cell(row=grand_row_idx, column=9).font.bold is True


def test_purchase_order_export_csv_formula_sanitization():
    from app.services.purchase_order_service import PurchaseOrderService

    assert PurchaseOrderService._sanitize_csv_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
    assert PurchaseOrderService._sanitize_csv_cell("+1+1") == "'+1+1"
    assert PurchaseOrderService._sanitize_csv_cell("-100") == "'-100"
    assert PurchaseOrderService._sanitize_csv_cell("@SUM(A1)") == "'@SUM(A1)"
    assert PurchaseOrderService._sanitize_csv_cell("Normal Laptop") == "Normal Laptop"
    assert PurchaseOrderService._sanitize_csv_cell(None) == ""


def test_purchase_order_receive_schema_no_root_batch_expiry_and_validations(tenant_fixture):
    from datetime import date, timedelta
    from app.schemas.purchase_order import PurchaseOrderReceive, PurchaseOrderReceiveItem

    # 1. Root-level duplicate batch_number & expiry_date removed from PurchaseOrderReceive
    assert "batch_number" not in PurchaseOrderReceive.model_fields
    assert "expiry_date" not in PurchaseOrderReceive.model_fields
    assert "batch_number" in PurchaseOrderReceiveItem.model_fields
    assert "expiry_date" in PurchaseOrderReceiveItem.model_fields

    # OpenAPI schema also reflects removal of root fields
    openapi_resp = client.get("/api/v1/openapi.json")
    assert openapi_resp.status_code == 200
    schemas = openapi_resp.json()["components"]["schemas"]
    recv_props = schemas["PurchaseOrderReceive"]["properties"]
    item_props = schemas["PurchaseOrderReceiveItem"]["properties"]
    assert "batch_number" not in recv_props
    assert "expiry_date" not in recv_props
    assert "batch_number" in item_props
    assert "expiry_date" in item_props

    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    create_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "invoice_number": f"INV-RCV-{uuid.uuid4().hex[:6].upper()}",
            "items": [{"product_id": p1, "quantity": 5, "unit_cost": 100.00}],
        },
        headers=headers,
    )
    assert create_resp.status_code == 201, create_resp.text
    po_id = create_resp.json()["id"]

    # 2. Invalid path ID rejected with 422
    r_bad_id = client.post("/api/v1/purchase-orders/0/receive", json={}, headers=headers)
    assert r_bad_id.status_code == 422

    # 3. Placeholder or pure numeric random batch_number rejected with 422
    for bad_batch in ("null", "string", "test", "undefined", "12345", "8451248751", "5214875415", "----", "aaaa"):
        r_bad_batch = client.post(
            f"/api/v1/purchase-orders/{po_id}/receive",
            json={"items": [{"product_id": p1, "quantity": 1, "batch_number": bad_batch}]},
            headers=headers,
        )
        assert r_bad_batch.status_code == 422, f"Expected 422 for '{bad_batch}', got {r_bad_batch.status_code}"

    # 4. Past expiry_date rejected with 422
    past_date = str(date.today() - timedelta(days=1))
    r_past_exp = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={"items": [{"product_id": p1, "quantity": 1, "expiry_date": past_date}]},
        headers=headers,
    )
    assert r_past_exp.status_code == 422

    # 5. Empty items list rejected with 422
    r_empty = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={"items": []},
        headers=headers,
    )
    assert r_empty.status_code == 422

    # 6. Duplicate product_id in items rejected with 422
    r_dup = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={
            "items": [
                {"product_id": p1, "quantity": 1},
                {"product_id": p1, "quantity": 1},
            ]
        },
        headers=headers,
    )
    assert r_dup.status_code == 422

    # 7. Product not belonging to this PO rejected with 404
    r_unknown_prod = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={"items": [{"product_id": 999999, "quantity": 1}]},
        headers=headers,
    )
    assert r_unknown_prod.status_code == 404

    # 8. Valid item-level batch_number and future expiry_date succeeds (200)
    future_date = str(date.today() + timedelta(days=90))
    r_ok_item = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={
            "invoice_number": f"INV-DLV-{uuid.uuid4().hex[:6].upper()}",
            "notes": "Partial delivery received",
            "items": [
                {
                    "product_id": p1,
                    "quantity": 2,
                    "batch_number": "LOT-2026-NOV-01",
                    "expiry_date": future_date,
                }
            ],
        },
        headers=headers,
    )
    assert r_ok_item.status_code == 200, r_ok_item.text
    assert r_ok_item.json()["status"] == "partially_received"
    assert r_ok_item.json()["total_received_quantity"] == 2
    assert r_ok_item.json()["items"][0]["batch_number"] == "LOT-2026-NOV-01"
    assert r_ok_item.json()["items"][0]["expiry_date"] == future_date
    assert len(r_ok_item.json()["items"][0]["received_batches"]) == 1
    assert r_ok_item.json()["items"][0]["received_batches"][0]["batch_number"] == "LOT-2026-NOV-01"

    # 9. Receiving remaining balance without items succeeds for non-batch-tracked product (200)
    r_ok_rest = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={"notes": "Remaining items received"},
        headers=headers,
    )
    assert r_ok_rest.status_code == 200, r_ok_rest.text
    assert r_ok_rest.json()["status"] == "received"
    assert r_ok_rest.json()["remaining_quantity"] == 0


def test_purchase_order_receive_respects_product_batch_and_expiry_tracking(tenant_fixture):
    from datetime import date, timedelta

    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]

    future_date = str(date.today() + timedelta(days=120))

    # 1. Create a product with track_batch=True and track_expiry=True
    prod_resp = client.post(
        "/api/v1/products",
        json={
            "name": "Tracked Dairy Milk",
            "sku": f"TRK-{uuid.uuid4().hex[:6].upper()}",
            "selling_price": "80.00",
            "cost_price": "50.00",
            "track_batch": True,
            "track_expiry": True,
            "batch_number": "INIT-BATCH-01",
            "expiry_date": future_date,
        },
        headers=headers,
    )
    assert prod_resp.status_code == 201, prod_resp.text
    tracked_prod_id = prod_resp.json()["id"]

    # 2. Create PO (batch_number is not needed at PO creation)
    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": tracked_prod_id, "quantity": 4, "unit_cost": 50.00}],
        },
        headers=headers,
    )
    assert po_resp.status_code == 201, po_resp.text
    po_id = po_resp.json()["id"]

    # 3. Receiving without batch_number / items for batch-tracked product -> 400
    r_missing_items = client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)
    assert r_missing_items.status_code == 400

    r_missing_batch = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={"items": [{"product_id": tracked_prod_id, "quantity": 2, "expiry_date": future_date}]},
        headers=headers,
    )
    assert r_missing_batch.status_code == 400

    # 4. Receiving without expiry_date for expiry-tracked product -> 400
    r_missing_exp = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={"items": [{"product_id": tracked_prod_id, "quantity": 2, "batch_number": "BATCH-TRK-01"}]},
        headers=headers,
    )
    assert r_missing_exp.status_code == 400

    # 5. Receiving with valid batch_number and expiry_date -> 200 and present in response
    r_valid = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={
            "items": [
                {
                    "product_id": tracked_prod_id,
                    "quantity": 4,
                    "batch_number": "BATCH-TRK-01",
                    "expiry_date": future_date,
                }
            ]
        },
        headers=headers,
    )
    assert r_valid.status_code == 200, r_valid.text
    item_out = r_valid.json()["items"][0]
    assert item_out["batch_number"] == "BATCH-TRK-01"
    assert item_out["expiry_date"] == future_date
    assert item_out["received_batches"][0]["batch_number"] == "BATCH-TRK-01"


def test_purchase_order_status_endpoint_blocks_duplicate_workflow_transitions_and_allows_draft_reopen(tenant_fixture):
    headers = tenant_fixture["headers"]
    store_id = tenant_fixture["store_id"]
    supplier_id = tenant_fixture["supplier_id"]
    p1 = tenant_fixture["product_1_id"]

    # Create draft PO
    create_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": p1, "quantity": 3, "unit_cost": 100.00}],
        },
        headers=headers,
    )
    assert create_resp.status_code == 201, create_resp.text
    po_id = create_resp.json()["id"]

    # 1. Invalid / duplicate workflow statuses & placeholders rejected with 422
    for invalid_status in ("null", "string", "approved", "partially_received", "received", "cancelled", ""):
        r_bad = client.patch(
            f"/api/v1/purchase-orders/{po_id}/status",
            json={"status": invalid_status},
            headers=headers,
        )
        assert r_bad.status_code == 422, f"Expected 422 for '{invalid_status}', got {r_bad.status_code}: {r_bad.text}"

    # 2. Invalid path IDs rejected with 422
    assert client.patch("/api/v1/purchase-orders/0/status", json={"status": "draft"}, headers=headers).status_code == 422
    assert client.post("/api/v1/purchase-orders/0/approve", json={}, headers=headers).status_code == 422
    assert client.post("/api/v1/purchase-orders/0/cancel", json={"reason": "Supplier unavailable"}, headers=headers).status_code == 422

    # 3. Same-status draft -> draft rejected with 409
    r_same = client.patch(
        f"/api/v1/purchase-orders/{po_id}/status",
        json={"status": "draft"},
        headers=headers,
    )
    assert r_same.status_code == 409

    # 4. Approve via dedicated /approve endpoint
    r_app = client.post(
        f"/api/v1/purchase-orders/{po_id}/approve",
        json={"notes": "Approved for dispatch"},
        headers=headers,
    )
    assert r_app.status_code == 200
    assert r_app.json()["status"] == "approved"
    assert r_app.json()["approved_at"] is not None

    # 5. Reopen unreceived approved PO back to draft via PATCH /status
    r_reopen = client.patch(
        f"/api/v1/purchase-orders/{po_id}/status",
        json={"status": "draft"},
        headers=headers,
    )
    assert r_reopen.status_code == 200, r_reopen.text
    assert r_reopen.json()["status"] == "draft"
    assert r_reopen.json()["approved_by_id"] is None
    assert r_reopen.json()["approved_at"] is None

    # 6. Partially received PO cannot be reverted to draft (409)
    r_part = client.post(
        f"/api/v1/purchase-orders/{po_id}/receive",
        json={"items": [{"product_id": p1, "quantity": 1}]},
        headers=headers,
    )
    assert r_part.status_code == 200
    assert r_part.json()["status"] == "partially_received"

    r_part_revert = client.patch(
        f"/api/v1/purchase-orders/{po_id}/status",
        json={"status": "draft"},
        headers=headers,
    )
    assert r_part_revert.status_code == 409
