import uuid
from decimal import Decimal
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import SessionLocal
from app.models.store import Store
from app.models.warehouse import Warehouse
from app.models.product import Product
from app.models.supplier import Supplier
from app.models.inventory import Inventory, StockMovement
from app.models.user import User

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
        name=f"Main-Store-{uuid.uuid4().hex[:4]}",
        address="123 Retail St",
        is_active=True,
        is_main=True,
    )
    db.add(store)
    db.commit()
    db.refresh(store)

    # Create Warehouse
    warehouse = Warehouse(
        tenant_id=tenant_id,
        name=f"Central-WH-{uuid.uuid4().hex[:4]}",
        code=f"WH-{uuid.uuid4().hex[:6].upper()}",
        address="Warehouse Plot 99",
        is_active=True,
    )
    db.add(warehouse)
    db.commit()
    db.refresh(warehouse)

    # Create Supplier
    supplier = Supplier(
        tenant_id=tenant_id,
        name=f"Supplier-{uuid.uuid4().hex[:4]}",
        contact_person="Rajesh Kumar",
        email=f"sup-{uuid.uuid4().hex[:6]}@example.com",
        phone=f"9823{uuid.uuid4().hex[:6].upper()}",
        address="MIDC Industrial Area",
        is_active=True,
    )
    db.add(supplier)
    db.commit()
    db.refresh(supplier)

    # Create Product
    product = Product(
        tenant_id=tenant_id,
        name=f"Basmati Rice 5kg-{uuid.uuid4().hex[:4]}",
        sku=f"SKU-{uuid.uuid4().hex[:8].upper()}",
        price=Decimal("450.00"),
        cost_price=Decimal("350.00"),
        is_active=True,
    )
    db.add(product)
    db.commit()
    db.refresh(product)

    data = {
        "headers": headers,
        "tenant_id": tenant_id,
        "user_id": user.id,
        "store_id": store.id,
        "warehouse_id": warehouse.id,
        "supplier_id": supplier.id,
        "product_id": product.id,
    }
    db.close()
    return data


@pytest.fixture
def tenant_a():
    return create_tenant_session("por-a")


@pytest.fixture
def tenant_b():
    return create_tenant_session("por-b")


# =====================================================================
# 1. Create Return, Auto-numbering & Item Enrichment
# =====================================================================

def test_create_purchase_order_return_and_enrichment(tenant_a):
    headers = tenant_a["headers"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    # 1. Create and receive PO
    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 50, "unit_cost": 300.00}],
        },
        headers=headers,
    )
    assert po_resp.status_code == 201, po_resp.text
    po_data = po_resp.json()
    po_id = po_data["id"]
    po_item_id = po_data["items"][0]["id"]

    # Receive PO into inventory
    rec_resp = client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)
    assert rec_resp.status_code == 200, rec_resp.text

    # 2. Create Purchase Order Return for 10 units
    ret_resp = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Damaged goods packaging",
            "items": [
                {
                    "purchase_order_item_id": po_item_id,
                    "quantity": 10,
                    "batch_number": "BATCH-001",
                    "item_reason": "Torn Bag",
                }
            ],
        },
        headers=headers,
    )
    assert ret_resp.status_code == 201, ret_resp.text
    ret_data = ret_resp.json()

    assert "remarks" not in ret_data
    assert ret_data["status"] == "requested"
    assert ret_data["return_number"].startswith("POR-")
    assert ret_data["debit_note_number"].startswith("DN-")
    assert ret_data["supplier_id"] == supplier_id
    assert ret_data["supplier_name"] is not None
    assert float(ret_data["total_amount"]) == 3000.00
    assert len(ret_data["items"]) == 1
    assert ret_data["items"][0]["product_name"] is not None
    assert ret_data["items"][0]["product_sku"] is not None
    assert ret_data["items"][0]["batch_number"] == "BATCH-001"
    assert ret_data["items"][0]["item_reason"] == "Torn Bag"


# =====================================================================
# 2. Over-Return on Unreceived Goods Blocked & Partial PO Support
# =====================================================================

def test_over_return_on_unreceived_goods_blocked(tenant_a):
    headers = tenant_a["headers"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    # 1. Create PO for 100 units
    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 100, "unit_cost": 250.00}],
        },
        headers=headers,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]

    # In draft state, creating return must fail with 409
    draft_ret = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Defective stock",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 10}],
        },
        headers=headers,
    )
    assert draft_ret.status_code == 409

    # 2. Receive partially via GRN (30 units received)
    grn_resp = client.post(
        "/api/v1/grn",
        json={
            "purchase_order_id": po_id,
            "items": [{"product_id": product_id, "ordered_quantity": 100, "received_quantity": 30}],
        },
        headers=headers,
    )
    grn_id = grn_resp.json()["id"]
    client.post(f"/api/v1/grn/{grn_id}/receive", headers=headers)

    # Verify PO status is partially_received
    po_check = client.get(f"/api/v1/purchase-orders/{po_id}", headers=headers).json()
    assert po_check["status"] == "partially_received"

    # 3. Attempting to return 50 units (more than 30 received) MUST be rejected with 409!
    over_ret = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Excess return attempt",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 50}],
        },
        headers=headers,
    )
    assert over_ret.status_code == 409, f"Expected 409, got {over_ret.status_code}: {over_ret.text}"
    assert "cannot exceed remaining returnable quantity" in over_ret.text

    # 4. Returning 10 units (<= 30 received) MUST succeed!
    valid_ret = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "10 Defective units found in partial delivery",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 10}],
        },
        headers=headers,
    )
    assert valid_ret.status_code == 201


# =====================================================================
# 3. Full Lifecycle: Approve -> Complete -> Stock Deduction
# =====================================================================

def test_return_lifecycle_approve_and_complete_deducts_inventory(tenant_a):
    headers = tenant_a["headers"]
    tenant_id = tenant_a["tenant_id"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    # Create & receive PO for 40 units
    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 40, "unit_cost": 200.00}],
        },
        headers=headers,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)

    # Initial stock must be 40
    db = SessionLocal()
    inv_before = db.query(Inventory).filter(
        Inventory.tenant_id == tenant_id,
        Inventory.store_id == store_id,
        Inventory.product_id == product_id,
    ).first()
    assert inv_before.quantity == Decimal("40.0000")
    db.close()

    # Create return for 15 units
    ret_resp = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Vendor recall",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 15}],
        },
        headers=headers,
    )
    ret_id = ret_resp.json()["id"]

    # 1. Approve return via unified PATCH /status
    appr_resp = client.patch(
        f"/api/v1/purchase-order-returns/{ret_id}/status",
        json={"status": "approved"},
        headers=headers,
    )
    assert appr_resp.status_code == 200
    assert appr_resp.json()["status"] == "approved"
    assert appr_resp.json()["approved_at"] is not None
    assert appr_resp.json()["approved_by_id"] is not None

    # Stock is not deducted yet in approved state
    db = SessionLocal()
    inv_mid = db.query(Inventory).filter(
        Inventory.tenant_id == tenant_id,
        Inventory.store_id == store_id,
        Inventory.product_id == product_id,
    ).first()
    assert inv_mid.quantity == Decimal("40.0000")
    db.close()

    # 2. Complete return via unified PATCH /status
    comp_resp = client.patch(
        f"/api/v1/purchase-order-returns/{ret_id}/status",
        json={"status": "completed"},
        headers=headers,
    )
    assert comp_resp.status_code == 200
    assert comp_resp.json()["status"] == "completed"
    assert comp_resp.json()["completed_at"] is not None

    # 3. Verify stock is reduced by 15 (40 - 15 = 25)
    db = SessionLocal()
    inv_after = db.query(Inventory).filter(
        Inventory.tenant_id == tenant_id,
        Inventory.store_id == store_id,
        Inventory.product_id == product_id,
    ).first()
    assert inv_after.quantity == Decimal("25.0000")

    # Verify StockMovement record
    movement = db.query(StockMovement).filter(
        StockMovement.tenant_id == tenant_id,
        StockMovement.store_id == store_id,
        StockMovement.product_id == product_id,
    ).order_by(StockMovement.id.desc()).first()
    assert movement is not None
    assert movement.quantity == 15
    assert "Vendor Return" in (movement.notes or "")
    db.close()


# =====================================================================
# 4. Status Patching Synchronization (No Stock-Out Bypass)
# =====================================================================

def test_status_patch_completed_deducts_inventory(tenant_a):
    headers = tenant_a["headers"]
    tenant_id = tenant_a["tenant_id"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 20, "unit_cost": 150.00}],
        },
        headers=headers,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)

    ret_resp = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Wrong model shipped",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 8}],
        },
        headers=headers,
    )
    ret_id = ret_resp.json()["id"]

    # First approve via PATCH status
    p1 = client.patch(f"/api/v1/purchase-order-returns/{ret_id}/status", json={"status": "approved"}, headers=headers)
    assert p1.status_code == 200
    assert p1.json()["status"] == "approved"

    # Then complete via PATCH status
    p2 = client.patch(f"/api/v1/purchase-order-returns/{ret_id}/status", json={"status": "completed"}, headers=headers)
    assert p2.status_code == 200
    assert p2.json()["status"] == "completed"

    # Verify inventory was deducted: 20 - 8 = 12
    db = SessionLocal()
    inv = db.query(Inventory).filter(
        Inventory.tenant_id == tenant_id,
        Inventory.store_id == store_id,
        Inventory.product_id == product_id,
    ).first()
    assert inv.quantity == Decimal("12.0000")
    db.close()


# =====================================================================
# 5. Reject Return with Reason
# =====================================================================

def test_reject_purchase_order_return_with_reason(tenant_a):
    headers = tenant_a["headers"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 10, "unit_cost": 100.00}],
        },
        headers=headers,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)

    ret_resp = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Customer cancellation",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 5}],
        },
        headers=headers,
    )
    ret_id = ret_resp.json()["id"]

    # Reject with mandatory explanation via unified PATCH /status
    rej_resp = client.patch(
        f"/api/v1/purchase-order-returns/{ret_id}/status",
        json={"status": "rejected", "rejection_reason": "Vendor return window of 7 days expired"},
        headers=headers,
    )
    assert rej_resp.status_code == 200
    rej_data = rej_resp.json()
    assert rej_data["status"] == "rejected"
    assert rej_data["rejection_reason"] == "Vendor return window of 7 days expired"
    assert rej_data["rejected_at"] is not None
    assert rej_data["rejected_by_id"] is not None

    # Cannot complete a rejected return
    c_resp = client.patch(
        f"/api/v1/purchase-order-returns/{ret_id}/status",
        json={"status": "completed"},
        headers=headers,
    )
    assert c_resp.status_code == 409


# =====================================================================
# 6. Listing, Filters, Search & Dashboard Stats
# =====================================================================

def test_returns_dashboard_stats_and_by_number_and_export(tenant_a):
    headers = tenant_a["headers"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 25, "unit_cost": 200.00}],
        },
        headers=headers,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)

    ret_resp = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Expired batch received",
            "debit_note_number": f"DN-CUSTOM-{uuid.uuid4().hex[:6].upper()}",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 10}],
        },
        headers=headers,
    )
    ret_data = ret_resp.json()
    ret_id = ret_data["id"]
    ret_number = ret_data["return_number"]
    dn_number = ret_data["debit_note_number"]

    # 1. Stats endpoint
    stats_resp = client.get("/api/v1/purchase-order-returns/stats", headers=headers)
    assert stats_resp.status_code == 200
    stats = stats_resp.json()
    assert stats["total_returns"] >= 1
    assert float(stats["total_debit_amount"]) >= 2000.00
    assert len(stats["top_reasons"]) >= 1

    # 2. Direct by-number lookup
    by_num_resp = client.get(f"/api/v1/purchase-order-returns/by-number/{ret_number}", headers=headers)
    assert by_num_resp.status_code == 200
    assert by_num_resp.json()["id"] == ret_id

    # Lookup by debit note number
    by_dn_resp = client.get(f"/api/v1/purchase-order-returns/by-number/{dn_number}", headers=headers)
    assert by_dn_resp.status_code == 200
    assert by_dn_resp.json()["id"] == ret_id

    # 3. Export CSV via format=csv on /{return_id}/pdf
    csv_resp = client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?format=csv", headers=headers)
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    assert ret_number in csv_resp.text
    assert "DEBIT NOTE / VENDOR RETURN SLIP" in csv_resp.text


# =====================================================================
# 7. Debit Note / Return Slip PDF Generation
# =====================================================================

def test_purchase_order_return_pdf_export(tenant_a):
    headers = tenant_a["headers"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 15, "unit_cost": 180.00}],
        },
        headers=headers,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)

    ret_resp = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Transit damage",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 5}],
        },
        headers=headers,
    )
    ret_id = ret_resp.json()["id"]

    # Preview mode
    pdf_prev = client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?mode=preview", headers=headers)
    assert pdf_prev.status_code == 200
    assert pdf_prev.headers["content-type"] == "application/pdf"
    assert "inline" in pdf_prev.headers["content-disposition"]
    assert pdf_prev.content.startswith(b"%PDF-")

    # Download mode
    pdf_down = client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?mode=download", headers=headers)
    assert pdf_down.status_code == 200
    assert pdf_down.headers["content-type"] == "application/pdf"
    assert "attachment" in pdf_down.headers["content-disposition"]
    assert pdf_down.content.startswith(b"%PDF-")

    # Excel mode
    excel_down = client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?format=excel", headers=headers)
    assert excel_down.status_code == 200
    assert "spreadsheetml" in excel_down.headers["content-type"]
    assert "attachment" in excel_down.headers["content-disposition"]
    assert len(excel_down.content) > 100


# =====================================================================
# 8. Cross-Tenant Security Isolation
# =====================================================================

def test_returns_cross_tenant_isolation(tenant_a, tenant_b):
    headers_a = tenant_a["headers"]
    headers_b = tenant_b["headers"]
    supplier_a = tenant_a["supplier_id"]
    store_a = tenant_a["store_id"]
    product_a = tenant_a["product_id"]

    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_a,
            "store_id": store_a,
            "items": [{"product_id": product_a, "quantity": 10, "unit_cost": 100.00}],
        },
        headers=headers_a,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers_a)

    ret_resp = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Confidential return",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 2}],
        },
        headers=headers_a,
    )
    ret_a_id = ret_resp.json()["id"]

    # Tenant B cannot view Tenant A's return
    get_b = client.get(f"/api/v1/purchase-order-returns/{ret_a_id}", headers=headers_b)
    assert get_b.status_code == 404

    # Tenant B cannot update status of Tenant A's return
    appr_b = client.patch(
        f"/api/v1/purchase-order-returns/{ret_a_id}/status",
        json={"status": "approved"},
        headers=headers_b,
    )
    assert appr_b.status_code == 404

    comp_b = client.patch(
        f"/api/v1/purchase-order-returns/{ret_a_id}/status",
        json={"status": "completed"},
        headers=headers_b,
    )
    assert comp_b.status_code == 404

    # Tenant B cannot download Tenant A's PDF
    pdf_b = client.get(f"/api/v1/purchase-order-returns/{ret_a_id}/pdf", headers=headers_b)
    assert pdf_b.status_code == 404


# =====================================================================
# 9. Random & Invalid Garbage Values Blocked
# =====================================================================

def test_purchase_order_returns_invalid_random_values_rejected(tenant_a):
    headers = tenant_a["headers"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 10, "unit_cost": 100.00}],
        },
        headers=headers,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)

    invalid_reasons = [
        "ppppp",
        "123455",
        "!@#$$",
        "((()))",
        "\\\\\\\\",
        "|||||",
        "{{{}}}",
        "[[[]]]",
        "::::;;;;",
        "????////",
        "string",
        "null",
        "@#$p0*&",
        "     ",
    ]

    for val in invalid_reasons:
        # Invalid reason in create return must return 422
        resp = client.post(
            "/api/v1/purchase-order-returns",
            json={
                "purchase_order_id": po_id,
                "reason": val,
                "items": [{"purchase_order_item_id": po_item_id, "quantity": 1}],
            },
            headers=headers,
        )
        assert resp.status_code == 422, f"Expected 422 for reason '{val}', got {resp.status_code}: {resp.text}"

    invalid_debit_notes = [
        "ppppp",
        "0000",
        "!@#$$",
        "((()))",
        "\\\\\\\\",
        "|||||",
        "{{{}}}",
        "[[[]]]",
        "::::;;;;",
        "????////",
        "string",
        "null",
        "@#$p0*&",
        "     ",
    ]

    for val in invalid_debit_notes:
        # Invalid debit_note_number must return 422
        resp_dn = client.post(
            "/api/v1/purchase-order-returns",
            json={
                "purchase_order_id": po_id,
                "reason": "Damaged items return",
                "debit_note_number": val,
                "items": [{"purchase_order_item_id": po_item_id, "quantity": 1}],
            },
            headers=headers,
        )
        assert resp_dn.status_code == 422, f"Expected 422 for debit_note_number '{val}', got {resp_dn.status_code}: {resp_dn.text}"

def test_delete_purchase_order_return_lifecycle(tenant_a, tenant_b):
    headers_a = tenant_a["headers"]
    headers_b = tenant_b["headers"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    # 1. Invalid ID validation (0, -1, string)
    resp_zero = client.delete("/api/v1/purchase-order-returns/0", headers=headers_a)
    assert resp_zero.status_code == 422

    resp_neg = client.delete("/api/v1/purchase-order-returns/-5", headers=headers_a)
    assert resp_neg.status_code == 422

    resp_str = client.delete("/api/v1/purchase-order-returns/abc", headers=headers_a)
    assert resp_str.status_code == 422

    # 2. Non-existent ID returns 404
    resp_404 = client.delete("/api/v1/purchase-order-returns/999999", headers=headers_a)
    assert resp_404.status_code == 404

    # 3. Create PO and return for testing successful deletion
    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 10, "unit_cost": 100.00}],
        },
        headers=headers_a,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers_a)

    # Create Return 1 (status: requested)
    ret_resp1 = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Test return requested for delete",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 1}],
        },
        headers=headers_a,
    )
    assert ret_resp1.status_code == 201
    ret1_id = ret_resp1.json()["id"]
    ret1_number = ret_resp1.json()["return_number"]

    # Tenant B cannot delete Tenant A's return (Cross-tenant isolation -> 404)
    resp_cross = client.delete(f"/api/v1/purchase-order-returns/{ret1_id}", headers=headers_b)
    assert resp_cross.status_code == 404

    # Successfully delete Return 1 (requested status)
    del_resp1 = client.delete(f"/api/v1/purchase-order-returns/{ret1_id}", headers=headers_a)
    assert del_resp1.status_code == 200
    assert del_resp1.json()["success"] is True
    assert del_resp1.json()["message"] == "Purchase order return deleted successfully"
    assert del_resp1.json()["data"]["id"] == ret1_id
    assert del_resp1.json()["data"]["return_number"] == ret1_number

    # Verify Return 1 no longer exists (404)
    get_del = client.get(f"/api/v1/purchase-order-returns/{ret1_id}", headers=headers_a)
    assert get_del.status_code == 404

    # Create Return 2 (status: rejected)
    ret_resp2 = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Test return to be rejected then deleted",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 1}],
        },
        headers=headers_a,
    )
    ret2_id = ret_resp2.json()["id"]
    client.patch(
        f"/api/v1/purchase-order-returns/{ret2_id}/status",
        json={"status": "rejected", "rejection_reason": "Vendor rejected return request"},
        headers=headers_a,
    )

    # Delete rejected return -> 200 OK
    del_resp2 = client.delete(f"/api/v1/purchase-order-returns/{ret2_id}", headers=headers_a)
    assert del_resp2.status_code == 200
    assert del_resp2.json()["success"] is True

    # Create Return 3 (status: approved)
    ret_resp3 = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Test return approved delete blocked",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 1}],
        },
        headers=headers_a,
    )
    ret3_id = ret_resp3.json()["id"]
    client.patch(
        f"/api/v1/purchase-order-returns/{ret3_id}/status",
        json={"status": "approved"},
        headers=headers_a,
    )

    # Delete approved return -> 409 Conflict
    del_resp3 = client.delete(f"/api/v1/purchase-order-returns/{ret3_id}", headers=headers_a)
    assert del_resp3.status_code == 409

    # Complete Return 3 (status: completed)
    client.patch(
        f"/api/v1/purchase-order-returns/{ret3_id}/status",
        json={"status": "completed"},
        headers=headers_a,
    )

    # Delete completed return -> 409 Conflict
    del_resp3_comp = client.delete(f"/api/v1/purchase-order-returns/{ret3_id}", headers=headers_a)
    assert del_resp3_comp.status_code == 409


def test_purchase_order_return_pdf_header_footer_and_validation(tenant_a):
    from datetime import datetime
    from app.schemas.document_setting import BrandingContext
    from app.services.document_renderer_service import DocumentRenderer

    headers = tenant_a["headers"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    # Create PO, receive it, and create return for endpoint validation tests
    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 5, "unit_cost": 120.00}],
        },
        headers=headers,
    )
    assert po_resp.status_code == 201
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)

    ret_resp = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Damaged goods packaging",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 2}],
        },
        headers=headers,
    )
    assert ret_resp.status_code == 201
    ret_id = ret_resp.json()["id"]

    # 1. Path / query parameter validations
    for bad_id in (0, -3):
        r_bad = client.get(f"/api/v1/purchase-order-returns/{bad_id}/pdf", headers=headers)
        assert r_bad.status_code == 422

    assert client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?format=xml", headers=headers).status_code == 422
    assert client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?mode=invalid", headers=headers).status_code == 422
    assert client.get("/api/v1/purchase-order-returns/999999/pdf", headers=headers).status_code == 404

    # 2. Rendered PDF contains proper header & footer without Rate (₹) glyph box or duplicate footer
    pdf_resp = client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?mode=download", headers=headers)
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"] == "application/pdf"
    assert b"DEBIT NOTE / VENDOR RETURN SLIP" in pdf_resp.content
    assert b"Rate \\(INR\\)" in pdf_resp.content
    assert b"Total \\(INR\\)" in pdf_resp.content
    assert b"Debit Note / PO Return" in pdf_resp.content
    assert b"Page 1 of 1" in pdf_resp.content

    # 3. CSV export includes UTF-8 BOM, structured LINE ITEMS / SUMMARY sections, and mode support
    csv_resp = client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?format=csv", headers=headers)
    assert csv_resp.status_code == 200
    assert csv_resp.content.startswith(b"\xef\xbb\xbf")
    assert "attachment" in csv_resp.headers["content-disposition"]
    assert csv_resp.headers.get("x-content-type-options") == "nosniff"
    csv_text = csv_resp.content.decode("utf-8-sig")
    assert "DEBIT NOTE / VENDOR RETURN SLIP" in csv_text
    assert "LINE ITEMS" in csv_text
    assert "SUMMARY" in csv_text
    assert "Total Debit Amount (INR)" in csv_text

    csv_prev = client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?format=csv&mode=preview", headers=headers)
    assert csv_prev.status_code == 200
    assert "inline" in csv_prev.headers["content-disposition"]

    # 4. Excel export has highlighted Debit Note banner, RETURN DETAILS, RETURN LINE ITEMS headings, and highlighted total
    import io
    import openpyxl

    xlsx_resp = client.get(f"/api/v1/purchase-order-returns/{ret_id}/pdf?format=excel", headers=headers)
    assert xlsx_resp.status_code == 200
    assert "attachment" in xlsx_resp.headers["content-disposition"]
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content))
    ws = wb.active
    assert ws["A1"].value == "DEBIT NOTE / VENDOR RETURN SLIP"
    assert ws["A1"].fill.start_color.rgb.endswith("D97706")
    assert ws["A1"].font.bold is True

    hdr_row = next((r[0].row for r in ws.iter_rows(min_row=1, max_row=ws.max_row) if r[0].value == "S.No"), None)
    assert hdr_row is not None
    for col_i in range(1, 9):
        c = ws.cell(row=hdr_row, column=col_i)
        assert c.fill.start_color.rgb.endswith("D97706")
        assert c.font.bold is True
        assert c.font.color.rgb.endswith("FFFFFF")

    tot_row = next((r for r in range(hdr_row + 1, ws.max_row + 1) if ws.cell(row=r, column=6).value == "Total Debit Amount (INR)"), None)
    assert tot_row is not None
    assert ws.cell(row=tot_row, column=8).fill.start_color.rgb.endswith("FEF3C7")
    assert ws.cell(row=tot_row, column=8).font.bold is True

    # 5. Multi-page Debit Note renderer: running header on page 2+ and single unified footer per page
    branding = BrandingContext(
        business_name="Maharashtra Mart Pvt Ltd",
        address="Shop No. 12 & 13, Ground Floor, Laxmi Road, Pune, Maharashtra 411030",
        phone="+91 98765 43210",
        email="care@maharashtramart.in",
        website="https://maharashtramart.in",
        gstin="27ABCDE1234F1Z5",
        show_gstin=True,
        footer_text="Custom Debit Note Terms Footer",
    )
    many_items = [
        {
            "product_id": i,
            "product_name": f"Wireless Mouse Model {i}",
            "product_sku": f"SKU-M-{i:03d}",
            "batch_number": f"LOT-2026-{i:03d}",
            "item_reason": "Damaged seal",
            "quantity": 1,
            "unit_price": 250.0,
            "total": 250.0,
        }
        for i in range(1, 36)
    ]
    dn_pdf = DocumentRenderer().render(
        "debit_note",
        {
            "id": 99,
            "return_number": "POR-20261126-000099",
            "debit_note_number": "DN-20261126-099",
            "purchase_order_number": "PO-MAIN-01-20261126-000001",
            "created_at": datetime(2026, 11, 26, 12, 0),
            "status": "completed",
            "reason": "Transit damage",
            "total_amount": 8750.0,
            "store_name": "Pune Main Store",
            "supplier_name": "Solapur Wholesale Distributors",
            "items": many_items,
        },
        branding,
    )
    assert dn_pdf.startswith(b"%PDF-") and b"%%EOF" in dn_pdf
    assert b"Page 1 of 2" in dn_pdf
    assert b"Page 2 of 2" in dn_pdf
    # Custom footer text appears once per page (2 pages -> exactly 2 occurrences, no duplicate _draw_footer)
    assert dn_pdf.count(b"Custom Debit Note Terms Footer") == 2
    assert b"Maharashtra Mart Pvt Ltd \x97 Debit Note / PO Return" in dn_pdf or b"Debit Note / PO Return" in dn_pdf


def test_purchase_order_return_unified_status_and_removed_duplicate_apis(tenant_a):
    headers = tenant_a["headers"]
    supplier_id = tenant_a["supplier_id"]
    store_id = tenant_a["store_id"]
    product_id = tenant_a["product_id"]

    # 1. Removed duplicate action routes must not appear in OpenAPI and must return 404/405
    openapi_paths = client.get("/api/v1/openapi.json").json()["paths"]
    assert "/api/v1/purchase-order-returns/{return_id}/approve" not in openapi_paths
    assert "/api/v1/purchase-order-returns/{return_id}/reject" not in openapi_paths
    assert "/api/v1/purchase-order-returns/{return_id}/complete" not in openapi_paths
    assert "/api/v1/purchase-order-returns/{return_id}/status" in openapi_paths

    po_resp = client.post(
        "/api/v1/purchase-orders",
        json={
            "supplier_id": supplier_id,
            "store_id": store_id,
            "items": [{"product_id": product_id, "quantity": 10, "unit_cost": 100.00}],
        },
        headers=headers,
    )
    po_id = po_resp.json()["id"]
    po_item_id = po_resp.json()["items"][0]["id"]
    client.post(f"/api/v1/purchase-orders/{po_id}/receive", json={}, headers=headers)

    ret_resp = client.post(
        "/api/v1/purchase-order-returns",
        json={
            "purchase_order_id": po_id,
            "reason": "Damaged goods packaging",
            "items": [{"purchase_order_item_id": po_item_id, "quantity": 2}],
        },
        headers=headers,
    )
    assert ret_resp.status_code == 201
    ret_id = ret_resp.json()["id"]

    for removed_action in ("approve", "reject", "complete"):
        r_gone = client.post(f"/api/v1/purchase-order-returns/{ret_id}/{removed_action}", headers=headers)
        assert r_gone.status_code in (404, 405)

    # 2. Invalid path ID and invalid/placeholder statuses rejected with 422
    assert client.patch("/api/v1/purchase-order-returns/0/status", json={"status": "approved"}, headers=headers).status_code == 422
    for bad_status in ("requested", "null", "string", "", "unknown"):
        r_bad = client.patch(
            f"/api/v1/purchase-order-returns/{ret_id}/status",
            json={"status": bad_status},
            headers=headers,
        )
        assert r_bad.status_code == 422, f"Expected 422 for status='{bad_status}', got {r_bad.status_code}"

    # 3. Reject without rejection_reason or with garbage rejection_reason -> 422
    assert client.patch(
        f"/api/v1/purchase-order-returns/{ret_id}/status",
        json={"status": "rejected"},
        headers=headers,
    ).status_code == 422

    for bad_reason in ("null", "string", "12345", "ppppp", "   "):
        assert client.patch(
            f"/api/v1/purchase-order-returns/{ret_id}/status",
            json={"status": "rejected", "rejection_reason": bad_reason},
            headers=headers,
        ).status_code == 422

    # 4. Providing rejection_reason with 'approved' or 'completed' -> 422
    assert client.patch(
        f"/api/v1/purchase-order-returns/{ret_id}/status",
        json={"status": "approved", "rejection_reason": "Should not be allowed"},
        headers=headers,
    ).status_code == 422

    # 5. Direct requested -> completed transition blocked (409)
    assert client.patch(
        f"/api/v1/purchase-order-returns/{ret_id}/status",
        json={"status": "completed"},
        headers=headers,
    ).status_code == 409

