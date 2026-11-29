from decimal import Decimal
from io import BytesIO
import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.core.database import SessionLocal
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.customer import Customer
from app.models.delivery import Delivery
from app.models.inventory import Inventory
from app.models.order import Order
from app.models.order_return import OrderReturn
from app.models.role import Role
from app.models.store import Store
from app.models.user import User

client = TestClient(app)


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def setup_pos_env(unique_slug):
    email = f"pos-{unique_slug}@test.com"
    client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": "POS Enterprise Test",
            "slug": unique_slug,
            "email": email,
            "admin_name": "POS Admin",
            "password": "testpass123",
        },
    )
    login = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "testpass123"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    store = client.post(
        "/api/v1/stores",
        json={"name": "SuperStore Pune", "code": f"SP-{unique_slug[:4]}"},
        headers=headers,
    ).json()

    # Product 1 with variants
    p1 = client.post(
        "/api/v1/products",
        json={"name": "Polo T-Shirt", "sku": f"TSHIRT-{unique_slug[:4]}", "price": "500.00"},
        headers=headers,
    ).json()

    v1 = client.post(
        f"/api/v1/products/{p1['id']}/variants",
        json={"variant_name": "Red M", "sku": f"RED-M-{unique_slug[:4]}", "selling_price": "500.00"},
        headers=headers,
    ).json()

    v2 = client.post(
        f"/api/v1/products/{p1['id']}/variants",
        json={"variant_name": "Blue L", "sku": f"BLU-L-{unique_slug[:4]}", "selling_price": "550.00"},
        headers=headers,
    ).json()

    # Product 2 standard
    p2 = client.post(
        "/api/v1/products",
        json={"name": "Denim Jeans", "sku": f"JEANS-{unique_slug[:4]}", "price": "1200.00"},
        headers=headers,
    ).json()

    # Stock in
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": store["id"], "product_id": p1["id"], "quantity": 100},
        headers=headers,
    )
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": store["id"], "product_id": p2["id"], "quantity": 50},
        headers=headers,
    )

    return headers, store, p1, v1, v2, p2


def test_variant_duplicate_validation(setup_pos_env):
    """Verify duplicate validation allows different variants of same product, but blocks identical items."""
    headers, store, p1, v1, v2, _ = setup_pos_env

    # 1. Same product, same variant -> should fail
    resp_dup = client.post(
        "/api/v1/orders",
        json={
            "store_id": store["id"],
            "items": [
                {"product_id": p1["id"], "variant_id": v1["id"], "quantity": 1},
                {"product_id": p1["id"], "variant_id": v1["id"], "quantity": 2},
            ],
        },
        headers=headers,
    )
    assert resp_dup.status_code == 422
    assert "duplicate products" in resp_dup.text.lower()

    # 2. Same product, distinct variants -> should succeed!
    resp_valid = client.post(
        "/api/v1/orders",
        json={
            "store_id": store["id"],
            "items": [
                {"product_id": p1["id"], "variant_id": v1["id"], "quantity": 1},
                {"product_id": p1["id"], "variant_id": v2["id"], "quantity": 2},
            ],
        },
        headers=headers,
    )
    assert resp_valid.status_code == 201
    data = resp_valid.json()
    assert len(data["items"]) == 2


def test_pos_order_no_delivery_creation(setup_pos_env, db):
    """Over-the-counter POS order should not create an unneeded Delivery record, while ecommerce orders do."""
    headers, store, p1, _, _, p2 = setup_pos_env

    # 1. POS order (walk-in)
    pos_order = client.post(
        "/api/v1/orders",
        json={
            "store_id": store["id"],
            "order_type": "pos",
            "items": [{"product_id": p2["id"], "quantity": 1}],
        },
        headers=headers,
    ).json()

    confirm_resp = client.post(f"/api/v1/orders/{pos_order['id']}/confirm", headers=headers)
    assert confirm_resp.status_code == 200

    # Verify no delivery record
    pos_delivery = db.query(Delivery).filter(Delivery.order_id == pos_order["id"]).first()
    assert pos_delivery is None

    # 2. Ecommerce order with delivery address
    ecom_order = client.post(
        "/api/v1/orders",
        json={
            "store_id": store["id"],
            "order_type": "ecommerce",
            "delivery_address": "Flat 402, MG Road, Pune",
            "items": [{"product_id": p2["id"], "quantity": 1}],
        },
        headers=headers,
    ).json()

    confirm_ecom = client.post(f"/api/v1/orders/{ecom_order['id']}/confirm", headers=headers)
    assert confirm_ecom.status_code == 200

    ecom_delivery = db.query(Delivery).filter(Delivery.order_id == ecom_order["id"]).first()
    assert ecom_delivery is not None
    assert ecom_delivery.status == "pending"


def test_order_cancellation_stock_restoration(setup_pos_env, db):
    """Cancelling a confirmed order with restore_stock=True restores deducted inventory."""
    headers, store, _, _, _, p2 = setup_pos_env

    # Check initial stock
    inv_before = db.query(Inventory).filter(
        Inventory.store_id == store["id"],
        Inventory.product_id == p2["id"]
    ).first()
    initial_qty = inv_before.quantity

    # Create and confirm order (takes 5 units)
    order = client.post(
        "/api/v1/orders",
        json={
            "store_id": store["id"],
            "items": [{"product_id": p2["id"], "quantity": 5}],
        },
        headers=headers,
    ).json()
    client.post(f"/api/v1/orders/{order['id']}/confirm", headers=headers)

    db.refresh(inv_before)
    assert inv_before.quantity == initial_qty - 5

    # Cancel with restore_stock=True
    cancel_resp = client.post(
        f"/api/v1/orders/{order['id']}/cancel?restore_stock=true",
        headers=headers,
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    db.refresh(inv_before)
    assert inv_before.quantity == initial_qty


def test_draft_order_add_items(setup_pos_env):
    """Adding line items to a draft order via POST /{order_id}/items."""
    headers, store, p1, _, _, p2 = setup_pos_env

    # Create draft with 1 item
    order = client.post(
        "/api/v1/orders",
        json={
            "store_id": store["id"],
            "items": [{"product_id": p1["id"], "quantity": 2}],
        },
        headers=headers,
    ).json()
    assert len(order["items"]) == 1

    # Add second item
    add_resp = client.post(
        f"/api/v1/orders/{order['id']}/items",
        json={
            "items": [{"product_id": p2["id"], "quantity": 1}],
        },
        headers=headers,
    )
    assert add_resp.status_code == 200
    updated = add_resp.json()
    assert len(updated["items"]) == 2
    assert float(updated["total_amount"]) > float(order["total_amount"])


def test_pos_checkout_atomic_flow(setup_pos_env):
    """POST /api/v1/orders/pos-checkout executes order + stock out + payment + invoice atomically."""
    headers, store, _, _, _, p2 = setup_pos_env

    checkout_payload = {
        "store_id": store["id"],
        "items": [{"product_id": p2["id"], "quantity": 2}],
        "payment": {
            "payment_method": "cash",
            "amount": "3000.00",
            "notes": "Customer paid with 3x1000 notes",
        },
        "generate_invoice": True,
    }

    resp = client.post("/api/v1/orders/pos-checkout", json=checkout_payload, headers=headers)
    assert resp.status_code == 201
    data = resp.json()

    # Order checks
    order = data["order"]
    assert order["status"] == "confirmed"
    assert order["payment_status"] == "paid"
    assert order["order_type"] == "pos"

    # Payment checks
    payment = data["payment"]
    assert payment is not None
    assert payment["status"] == "completed"
    assert payment["payment_method"] == "cash"
    assert float(payment["amount"]) == float(order["total_amount"])

    # Change due check
    expected_change = Decimal("3000.00") - Decimal(str(order["total_amount"]))
    assert Decimal(str(data["change_due"])) == expected_change

    # Invoice checks
    invoice = data["invoice"]
    assert invoice is not None
    assert invoice["status"] == "issued"
    assert invoice["order_id"] == order["id"]


def test_orders_stats_endpoint(setup_pos_env):
    """GET /api/v1/orders/stats returns real-time dashboard KPIs."""
    headers, store, _, _, _, _ = setup_pos_env

    resp = client.get(f"/api/v1/orders/stats?store_id={store['id']}", headers=headers)
    assert resp.status_code == 200
    stats = resp.json()
    assert "total_orders" in stats
    assert "total_revenue" in stats
    assert "draft_orders" in stats
    assert "pending_orders" in stats
    assert "confirmed_orders" in stats
    assert "processing_orders" in stats
    assert "shipped_orders" in stats
    assert "completed_orders" in stats
    assert "cancelled_orders" in stats
    assert "returned_orders" in stats
    assert "partially_returned_orders" in stats
    assert "refunded_orders" in stats
    assert "other_orders" in stats
    assert "average_order_value" in stats


def test_orders_stats_breakdown_matches_total_and_validations(setup_pos_env, db):
    """GET /api/v1/orders/stats sums all lifecycle statuses to total_orders and computes net revenue."""
    headers, store, _, _, _, _ = setup_pos_env
    store_id = store["id"]
    tenant_id = store["tenant_id"]

    cust = Customer(
        tenant_id=tenant_id,
        name="Return Stats Customer",
        phone="9822334488",
        status="active",
    )
    db.add(cust)
    db.flush()

    statuses_and_amounts = [
        ("draft", Decimal("100.00")),
        ("pending", Decimal("200.00")),
        ("confirmed", Decimal("300.00")),
        ("processing", Decimal("400.00")),
        ("shipped", Decimal("500.00")),
        ("delivered", Decimal("600.00")),
        ("cancelled", Decimal("700.00")),
        ("partially_returned", Decimal("1000.00")),
        ("returned", Decimal("800.00")),
        ("refunded", Decimal("900.00")),
    ]
    partial_order = None
    for idx, (st, amt) in enumerate(statuses_and_amounts, start=1):
        ord_obj = Order(
            tenant_id=tenant_id,
            store_id=store_id,
            customer_id=cust.id,
            order_number=f"ORD-STAT-{idx}",
            status=st,
            subtotal=amt,
            total_amount=amt,
        )
        db.add(ord_obj)
        if st == "partially_returned":
            partial_order = ord_obj
    db.flush()

    db.add(
        OrderReturn(
            tenant_id=tenant_id,
            order_id=partial_order.id,
            customer_id=cust.id,
            return_number="RET-STAT-1",
            return_type="refund",
            reason="Damaged item",
            status="completed",
            total_amount=Decimal("300.00"),
            refund_amount=Decimal("300.00"),
        )
    )
    db.commit()

    resp = client.get(f"/api/v1/orders/stats?store_id={store_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    stats = resp.json()

    status_sum = (
        stats["draft_orders"]
        + stats["pending_orders"]
        + stats["confirmed_orders"]
        + stats["processing_orders"]
        + stats["shipped_orders"]
        + stats["completed_orders"]
        + stats["cancelled_orders"]
        + stats["partially_returned_orders"]
        + stats["returned_orders"]
        + stats["refunded_orders"]
        + stats["other_orders"]
    )
    assert stats["total_orders"] == status_sum == 10
    assert stats["draft_orders"] == 1
    assert stats["pending_orders"] == 1
    assert stats["confirmed_orders"] == 1
    assert stats["processing_orders"] == 1
    assert stats["shipped_orders"] == 1
    assert stats["completed_orders"] == 1
    assert stats["cancelled_orders"] == 1
    assert stats["partially_returned_orders"] == 1
    assert stats["returned_orders"] == 1
    assert stats["refunded_orders"] == 1
    assert stats["other_orders"] == 0

    # Net Revenue counts confirmed(300)+processing(400)+shipped(500)+delivered(600)+(partially_returned(1000)-refund(300)) = 2500.00 / 5 = 500.00
    assert Decimal(str(stats["total_revenue"])) == Decimal("2500.00")
    assert Decimal(str(stats["average_order_value"])) == Decimal("500.00")

    # Validation checks
    assert client.get("/api/v1/orders/stats?store_id=0", headers=headers).status_code == 422
    assert client.get("/api/v1/orders/stats?store_id=-5", headers=headers).status_code == 422
    assert client.get("/api/v1/orders/stats?store_id=999999", headers=headers).status_code == 404
    assert client.get(
        "/api/v1/orders/stats",
        params={"date_from": "2026-11-28T10:00:00", "date_to": "2026-11-20T10:00:00"},
        headers=headers,
    ).status_code == 422


def test_order_receipt_endpoint(setup_pos_env):
    """GET /api/v1/orders/{order_id}/receipt returns structured details and formatted ASCII receipt."""
    headers, store, _, _, _, p2 = setup_pos_env

    order = client.post(
        "/api/v1/orders",
        json={
            "store_id": store["id"],
            "items": [{"product_id": p2["id"], "quantity": 1}],
        },
        headers=headers,
    ).json()

    receipt_resp = client.get(f"/api/v1/orders/{order['id']}/receipt", headers=headers)
    assert receipt_resp.status_code == 200
    receipt = receipt_resp.json()

    assert receipt["order_id"] == order["id"]
    assert receipt["store_name"] == store["name"]
    assert len(receipt["items"]) == 1
    assert "formatted_receipt" in receipt
    assert "TOTAL AMOUNT" in receipt["formatted_receipt"]
    assert store["name"] in receipt["formatted_receipt"]

    # Duplicate /thermal route is removed; /receipt handles all 7 modes + default JSON
    openapi_paths = app.openapi().get("paths", {})
    assert "/api/v1/orders/{order_id}/thermal" not in openapi_paths
    assert "/api/v1/orders/{order_id}/receipt" in openapi_paths
    assert client.get(f"/api/v1/orders/{order['id']}/thermal", headers=headers).status_code == 404
    assert client.get("/api/v1/orders/0/receipt", headers=headers).status_code == 422

    # Verify all 7 modes on /api/v1/orders/{order_id}/receipt
    # 1. Preview mode -> 80mm PNG
    prev_resp = client.get(f"/api/v1/orders/{order['id']}/receipt?mode=preview", headers=headers)
    assert prev_resp.status_code == 200
    assert "image/png" in prev_resp.headers["content-type"]
    assert prev_resp.content.startswith(b"\x89PNG")

    # 2. View mode -> HTML with auto-print
    view_resp = client.get(f"/api/v1/orders/{order['id']}/receipt?mode=view", headers=headers)
    assert view_resp.status_code == 200
    assert "text/html" in view_resp.headers["content-type"]
    assert "window.print()" in view_resp.text

    # 3. Download mode -> ESC/POS text attachment
    dl_resp = client.get(f"/api/v1/orders/{order['id']}/receipt?mode=download", headers=headers)
    assert dl_resp.status_code == 200
    assert "text/plain" in dl_resp.headers["content-type"]
    assert "attachment" in dl_resp.headers["content-disposition"]
    assert "TOTAL AMOUNT" in dl_resp.text

    # 4. PDF mode -> 80mm roll PDF
    pdf_resp = client.get(f"/api/v1/orders/{order['id']}/receipt?mode=pdf", headers=headers)
    assert pdf_resp.status_code == 200
    assert "application/pdf" in pdf_resp.headers["content-type"]
    assert pdf_resp.content.startswith(b"%PDF")

    # 5. HTML mode -> styled raw HTML
    html_resp = client.get(f"/api/v1/orders/{order['id']}/receipt?mode=html", headers=headers)
    assert html_resp.status_code == 200
    assert "text/html" in html_resp.headers["content-type"]

    # 6. JSON mode -> structured payload
    json_resp = client.get(f"/api/v1/orders/{order['id']}/receipt?mode=json", headers=headers)
    assert json_resp.status_code == 200
    assert json_resp.json()["order_id"] == order["id"]

    # 7. Text mode -> raw ESC/POS text stream
    text_resp = client.get(f"/api/v1/orders/{order['id']}/receipt?mode=text", headers=headers)
    assert text_resp.status_code == 200
    assert "text/plain" in text_resp.headers["content-type"]
    assert "TOTAL AMOUNT" in text_resp.text


def test_orders_export_endpoint(setup_pos_env, db):
    """GET /api/v1/orders/export exports Store Name (not ID) cleanly in Excel/CSV and enforces validations."""
    headers, store, _, _, _, p2 = setup_pos_env

    # Ensure at least one order exists (with formula-like note not breaking CSV / normal order present)
    create_resp = client.post(
        "/api/v1/orders",
        json={
            "store_id": store["id"],
            "items": [{"product_id": p2["id"], "quantity": 1}],
        },
        headers=headers,
    )
    assert create_resp.status_code == 201, create_resp.text

    # 1. Excel export
    excel_resp = client.get("/api/v1/orders/export?format=excel", headers=headers)
    assert excel_resp.status_code == 200
    assert "application/vnd.openxmlformats" in excel_resp.headers["content-type"]
    assert "orders.xlsx" in excel_resp.headers["content-disposition"]
    assert excel_resp.headers.get("x-content-type-options") == "nosniff"
    assert len(excel_resp.content) > 0

    wb = openpyxl.load_workbook(BytesIO(excel_resp.content))
    ws = wb.active
    sheet_headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
    assert "Store ID" not in sheet_headers
    assert "Store Name" in sheet_headers
    store_col = sheet_headers.index("Store Name") + 1
    assert ws.cell(row=2, column=store_col).value == store["name"]

    # 2. CSV export
    csv_resp = client.get("/api/v1/orders/export?format=csv", headers=headers)
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    assert "orders.csv" in csv_resp.headers["content-disposition"]
    csv_text = csv_resp.content.decode("utf-8-sig")
    assert "Order Number" in csv_text
    assert "Store Name" in csv_text
    assert "Store ID" not in csv_text
    assert store["name"] in csv_text

    # 3. Validation checks on format, status, order_type, store_id, date range
    assert client.get("/api/v1/orders/export?format=pdf", headers=headers).status_code == 422
    assert client.get("/api/v1/orders/export?format=%20%20", headers=headers).status_code == 422
    assert client.get("/api/v1/orders/export?format=csv&status=invalid_stat", headers=headers).status_code == 422
    assert client.get("/api/v1/orders/export?format=csv&order_type=invalid_type", headers=headers).status_code == 422
    assert client.get("/api/v1/orders/export?format=csv&order_type=exchange", headers=headers).status_code == 200
    assert client.get("/api/v1/orders/export?format=csv&store_id=0", headers=headers).status_code == 422
    assert client.get("/api/v1/orders/export?format=csv&store_id=999999", headers=headers).status_code == 404
    assert client.get(
        "/api/v1/orders/export",
        params={"format": "csv", "date_from": "2026-11-28T10:00:00", "date_to": "2026-11-20T10:00:00"},
        headers=headers,
    ).status_code == 422


def test_list_orders_filtering_and_search(setup_pos_env):
    """GET /api/v1/orders with search and status query parameters."""
    headers, store, _, _, _, p2 = setup_pos_env

    order = client.post(
        "/api/v1/orders",
        json={
            "store_id": store["id"],
            "items": [{"product_id": p2["id"], "quantity": 1}],
            "notes": "Urgent gift packing needed",
        },
        headers=headers,
    ).json()

    # Search by note keyword
    search_resp = client.get("/api/v1/orders?search=gift", headers=headers)
    assert search_resp.status_code == 200
    results = search_resp.json()
    assert any(o["id"] == order["id"] for o in results)

    # Filter by draft status
    status_resp = client.get("/api/v1/orders?status=draft", headers=headers)
    assert status_resp.status_code == 200
    assert all(o["status"] == "draft" for o in status_resp.json())


def test_confirmed_orders_sync_on_delivery_and_store_scoping(setup_pos_env, db):
    """Delivery lifecycle advances Order.status to delivered, list/stats counts match, and store users are scoped."""
    headers, store, _, _, _, p2 = setup_pos_env
    tenant_id = store["tenant_id"]
    store_id = store["id"]

    # Create and confirm an order with delivery
    create_resp = client.post(
        "/api/v1/orders",
        json={
            "store_id": store_id,
            "order_type": "ecommerce",
            "delivery_address": "MG Road, Pune 411001",
            "items": [{"product_id": p2["id"], "quantity": 1}],
        },
        headers=headers,
    )
    assert create_resp.status_code == 201, create_resp.text
    order_id = create_resp.json()["id"]

    confirm_resp = client.post(f"/api/v1/orders/{order_id}/confirm", headers=headers)
    assert confirm_resp.status_code == 200, confirm_resp.text
    assert confirm_resp.json()["status"] == "confirmed"

    # Both /orders/stats and /orders?status= CONFIRMED agree on 1 confirmed order
    stats_before = client.get(f"/api/v1/orders/stats?store_id={store_id}", headers=headers).json()
    list_before = client.get(f"/api/v1/orders?store_id={store_id}&status=%20CONFIRMED%20", headers=headers).json()
    assert stats_before["confirmed_orders"] == len(list_before) == 1
    assert stats_before["completed_orders"] == 0

    delivery = db.query(Delivery).filter(Delivery.order_id == order_id, Delivery.tenant_id == tenant_id).first()
    assert delivery is not None

    # Advance delivery -> assigned -> out_for_delivery -> delivered
    assert client.patch(f"/api/v1/delivery/{delivery.id}/status", json={"status": "assigned"}, headers=headers).status_code == 200
    assert client.get(f"/api/v1/orders/stats?store_id={store_id}", headers=headers).json()["processing_orders"] == 1

    assert client.patch(f"/api/v1/delivery/{delivery.id}/status", json={"status": "out_for_delivery"}, headers=headers).status_code == 200
    assert client.get(f"/api/v1/orders/stats?store_id={store_id}", headers=headers).json()["shipped_orders"] == 1

    assert client.patch(f"/api/v1/delivery/{delivery.id}/status", json={"status": "delivered"}, headers=headers).status_code == 200

    stats_after = client.get(f"/api/v1/orders/stats?store_id={store_id}", headers=headers).json()
    list_after_conf = client.get(f"/api/v1/orders?store_id={store_id}&status=confirmed", headers=headers).json()
    assert stats_after["confirmed_orders"] == len(list_after_conf) == 0
    assert stats_after["completed_orders"] == 1

    # Validation checks on /orders list
    assert client.get("/api/v1/orders?status=invalid_stat", headers=headers).status_code == 422
    assert client.get(
        "/api/v1/orders",
        params={"date_from": "2026-11-28T10:00:00", "date_to": "2026-11-20T10:00:00"},
        headers=headers,
    ).status_code == 422

    # Store-scoped user sees only their own store's orders/stats and gets 403 for other store
    store2 = Store(tenant_id=tenant_id, name="Second Branch", is_active=True)
    db.add(store2)
    db.flush()
    db.add(
        Order(
            tenant_id=tenant_id,
            store_id=store2.id,
            order_number="ORD-STORE2-1",
            status="confirmed",
            subtotal=Decimal("250.00"),
            total_amount=Decimal("250.00"),
        )
    )
    cashier_role = Role(
        tenant_id=tenant_id,
        name="store_cashier",
        permissions=["orders:read"],
    )
    db.add(cashier_role)
    db.flush()
    store_user = User(
        tenant_id=tenant_id,
        store_id=store_id,
        role_id=cashier_role.id,
        email="store1.cashier@test.com",
        password_hash=get_password_hash("Pass123!"),
        full_name="Store 1 Cashier",
        is_active=True,
    )
    db.add(store_user)
    db.commit()
    db.refresh(store_user)

    scoped_token = create_access_token(
        {
            "sub": str(store_user.id),
            "tenant_id": tenant_id,
            "role": "store_cashier",
            "store_id": store_id,
        }
    )
    scoped_headers = {"Authorization": f"Bearer {scoped_token}"}

    # Store-1 scoped stats omit store2's confirmed order even without store_id query param
    scoped_stats = client.get("/api/v1/orders/stats", headers=scoped_headers)
    assert scoped_stats.status_code == 200
    assert scoped_stats.json()["confirmed_orders"] == 0
    assert scoped_stats.json()["completed_orders"] == 1
    # Admin sees store2's confirmed order
    assert client.get("/api/v1/orders/stats", headers=headers).json()["confirmed_orders"] == 1
    # Store-1 user requesting store2 gets 403
    assert client.get(f"/api/v1/orders/stats?store_id={store2.id}", headers=scoped_headers).status_code == 403
    assert client.get(f"/api/v1/orders?store_id={store2.id}", headers=scoped_headers).status_code == 403


def test_update_order_variant_null_subtotal_recalc_and_validations(setup_pos_env, db):
    """PATCH /api/v1/orders/{order_id} accepts JSON null variants, recalculates subtotal before discount, and validates fields."""
    headers, store, p1, v1, _, p2 = setup_pos_env
    store_id = store["id"]

    # Create draft order with p2 (variant=None)
    create_resp = client.post(
        "/api/v1/orders",
        json={
            "store_id": store_id,
            "items": [{"product_id": p2["id"], "quantity": 1, "unit_price": 500, "variant": None}],
        },
        headers=headers,
    )
    assert create_resp.status_code == 201, create_resp.text
    order_id = create_resp.json()["id"]

    # 1. PATCH with variant=None + variant_id auto-resolves variant_name, accepts same status="draft",
    #    recalculates new subtotal BEFORE computing 10% discount (2 * 100 = 200 -> 10% discount = 20.00)
    patch_ok = client.patch(
        f"/api/v1/orders/{order_id}",
        json={
            "delivery_address": "MG Road, Pune",
            "delivery_pincode": "411001",
            "notes": "Updated draft order items",
            "status": "draft",
            "discount_amount": 10,
            "items": [
                {
                    "product_id": p1["id"],
                    "quantity": 2,
                    "unit_price": 100,
                    "discount": 0,
                    "variant": None,
                    "variant_id": v1["id"],
                }
            ],
        },
        headers=headers,
    )
    assert patch_ok.status_code == 200, patch_ok.text
    updated = patch_ok.json()
    assert updated["items"][0]["variant"] == v1["variant_name"]
    assert updated["items"][0]["variant_id"] == v1["id"]
    assert Decimal(str(updated["subtotal"])) == Decimal("200.00")
    assert Decimal(str(updated["discount_amount"])) == Decimal("20.00")
    assert updated["delivery_pincode"] == "411001"

    # 2. PATCH with variant=None and no variant_id also succeeds cleanly
    patch_null_var = client.patch(
        f"/api/v1/orders/{order_id}",
        json={
            "items": [{"product_id": p2["id"], "quantity": 1, "unit_price": 100, "variant": None}],
        },
        headers=headers,
    )
    assert patch_null_var.status_code == 200, patch_null_var.text
    assert patch_null_var.json()["items"][0]["variant"] is None

    # 3. Quoted string "null" variant is rejected with 422
    patch_str_null = client.patch(
        f"/api/v1/orders/{order_id}",
        json={
            "items": [{"product_id": p1["id"], "quantity": 1, "unit_price": 100, "variant": "null", "variant_id": v1["id"]}],
        },
        headers=headers,
    )
    assert patch_str_null.status_code == 422

    # 4. Empty items [], duplicate items, invalid pincode, different status, non-existent/mismatched variant_id, invalid order_id
    assert client.patch(f"/api/v1/orders/{order_id}", json={"items": []}, headers=headers).status_code == 422
    assert client.patch(
        f"/api/v1/orders/{order_id}",
        json={"items": [{"product_id": p2["id"], "quantity": 1}, {"product_id": p2["id"], "quantity": 2}]},
        headers=headers,
    ).status_code == 422
    assert client.patch(f"/api/v1/orders/{order_id}", json={"delivery_pincode": "000000"}, headers=headers).status_code == 422
    assert client.patch(f"/api/v1/orders/{order_id}", json={"delivery_pincode": "123"}, headers=headers).status_code == 422
    assert client.patch(f"/api/v1/orders/{order_id}", json={"status": "confirmed"}, headers=headers).status_code == 422
    assert client.patch(
        f"/api/v1/orders/{order_id}",
        json={"items": [{"product_id": p1["id"], "quantity": 1, "variant_id": 999999}]},
        headers=headers,
    ).status_code == 404
    assert client.patch(
        f"/api/v1/orders/{order_id}",
        json={"items": [{"product_id": p2["id"], "quantity": 1, "variant_id": v1["id"]}]},
        headers=headers,
    ).status_code == 400
    assert client.patch("/api/v1/orders/0", json={"notes": "Invalid ID"}, headers=headers).status_code == 422

