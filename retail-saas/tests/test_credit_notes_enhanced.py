import uuid
from decimal import Decimal
import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.fixture
def credit_note_setup(unique_slug):
    email = f"cn-admin-{unique_slug}@retailtest.com"
    client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": "Credit Note Test",
            "slug": unique_slug,
            "email": email,
            "admin_name": "CN Admin",
            "password": "Password123!",
        },
    )
    login = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # Store
    store = client.post(
        "/api/v1/stores",
        json={"name": "CN Store", "code": f"CNS-{unique_slug[-6:]}"},
        headers=headers,
    ).json()

    # Product
    product = client.post(
        "/api/v1/products",
        json={
            "name": "CN Product",
            "sku": f"SKU-CN-{unique_slug[-6:]}",
            "price": "500.00",
            "gst_rate": "18.00",
            "hsn_code": "6109",
        },
        headers=headers,
    ).json()

    # Inventory
    client.post(
        "/api/v1/inventory/stock-in",
        json={"store_id": store["id"], "product_id": product["id"], "quantity": 100},
        headers=headers,
    )

    # Invoice
    invoice_resp = client.post(
        "/api/v1/invoices",
        json={
            "store_id": store["id"],
            "same_state": True,
            "items": [
                {
                    "product_id": product["id"],
                    "quantity": 2,
                    "unit_price": "500.00",
                    "discount": "0.00",
                }
            ],
            "payments": [
                {
                    "payment_mode": "cash",
                    "amount": "1180.00",
                    "amount_tendered": "1200.00",
                    "change_due": "20.00",
                }
            ],
        },
        headers=headers,
    )
    assert invoice_resp.status_code == 201, invoice_resp.text
    invoice = invoice_resp.json()

    return {
        "headers": headers,
        "store_id": store["id"],
        "product_id": product["id"],
        "invoice_id": invoice["id"],
        "invoice_number": invoice["invoice_number"],
    }


def test_create_and_get_credit_note_by_number(credit_note_setup):
    headers = credit_note_setup["headers"]
    invoice_id = credit_note_setup["invoice_id"]

    # 1. Create Credit Note with valid_days and notes
    create_res = client.post(
        "/api/v1/credit-notes",
        json={
            "invoice_id": invoice_id,
            "refund_amount": "500.00",
            "reason": "Customer store credit exchange",
            "valid_days": 60,
            "notes": "VIP Customer loyalty credit",
        },
        headers=headers,
    )
    assert create_res.status_code == 201, create_res.text
    cn_data = create_res.json()

    assert cn_data["credit_note_no"].startswith("CN-")
    assert Decimal(str(cn_data["refund_amount"])) == Decimal("500.00")
    assert Decimal(str(cn_data["balance_amount"])) == Decimal("500.00")
    assert cn_data["status"] == "issued"
    assert cn_data["notes"] == "VIP Customer loyalty credit"
    assert cn_data["valid_until"] is not None

    cn_no = cn_data["credit_note_no"]

    # 2. Get Credit Note by ID
    get_res = client.get(f"/api/v1/credit-notes/{cn_data['id']}", headers=headers)
    assert get_res.status_code == 200
    assert get_res.json()["credit_note_no"] == cn_no

    # 3. Get Credit Note by human-readable number
    by_num_res = client.get(f"/api/v1/credit-notes/by-number/{cn_no}", headers=headers)
    assert by_num_res.status_code == 200
    assert by_num_res.json()["id"] == cn_data["id"]
    assert by_num_res.json()["invoice_number"] == credit_note_setup["invoice_number"]


def test_credit_note_validation_and_redemption_lifecycle(credit_note_setup):
    headers = credit_note_setup["headers"]
    invoice_id = credit_note_setup["invoice_id"]

    # Issue CN for 600.00
    create_res = client.post(
        "/api/v1/credit-notes",
        json={
            "invoice_id": invoice_id,
            "refund_amount": "600.00",
            "reason": "Counter partial return",
        },
        headers=headers,
    )
    assert create_res.status_code == 201
    cn_no = create_res.json()["credit_note_no"]

    # 1. Validate credit note against bill of 400.00
    val_res = client.post(
        "/api/v1/credit-notes/validate",
        json={"credit_note_no": cn_no, "bill_amount": "400.00"},
        headers=headers,
    )
    assert val_res.status_code == 200
    val_data = val_res.json()
    assert val_data["valid"] is True
    assert Decimal(str(val_data["balance_amount"])) == Decimal("600.00")
    assert Decimal(str(val_data["applicable_amount"])) == Decimal("400.00")

    # 2. Partial Redemption (redeem 350.00)
    red_res = client.post(
        "/api/v1/credit-notes/redeem",
        json={
            "credit_note_no": cn_no,
            "amount_to_redeem": "350.00",
            "notes": "Redeemed for Counter bill #102",
        },
        headers=headers,
    )
    assert red_res.status_code == 200, red_res.text
    red_data = red_res.json()
    assert red_data["success"] is True
    assert Decimal(str(red_data["amount_redeemed"])) == Decimal("350.00")
    assert Decimal(str(red_data["remaining_balance"])) == Decimal("250.00")
    assert red_data["status"] == "partially_redeemed"

    # 3. Check status is partially_redeemed
    cn_check = client.get(f"/api/v1/credit-notes/by-number/{cn_no}", headers=headers).json()
    assert cn_check["status"] == "partially_redeemed"
    assert Decimal(str(cn_check["balance_amount"])) == Decimal("250.00")

    # 4. Attempt to redeem more than remaining balance (e.g. 300.00 when balance is 250.00) -> Rejected
    over_res = client.post(
        "/api/v1/credit-notes/redeem",
        json={"credit_note_no": cn_no, "amount_to_redeem": "300.00"},
        headers=headers,
    )
    assert over_res.status_code == 400
    assert "exceeds available balance" in over_res.text

    # 5. Full remaining redemption (redeem remaining 250.00)
    full_res = client.post(
        "/api/v1/credit-notes/redeem",
        json={"credit_note_no": cn_no, "amount_to_redeem": "250.00"},
        headers=headers,
    )
    assert full_res.status_code == 200
    assert full_res.json()["status"] == "redeemed"
    assert Decimal(str(full_res.json()["remaining_balance"])) == Decimal("0.00")

    # 6. Validate now shows zero balance / invalid for further redemption
    val2 = client.post(
        "/api/v1/credit-notes/validate",
        json={"credit_note_no": cn_no},
        headers=headers,
    ).json()
    assert val2["valid"] is False
    assert "status is 'redeemed'" in val2["message"] or "zero remaining balance" in val2["message"]


def test_credit_note_filters_and_pagination(credit_note_setup):
    headers = credit_note_setup["headers"]
    invoice_id = credit_note_setup["invoice_id"]

    # List credit notes with status filter
    res = client.get(
        "/api/v1/credit-notes",
        params={"invoice_id": invoice_id, "page": 1, "page_size": 10},
        headers=headers,
    )
    assert res.status_code == 200
    items = res.json()
    assert isinstance(items, list)


def test_credit_note_thermal_voucher_json_and_text(credit_note_setup):
    headers = credit_note_setup["headers"]
    invoice_id = credit_note_setup["invoice_id"]

    # Issue a credit note
    create_res = client.post(
        "/api/v1/credit-notes",
        json={"invoice_id": invoice_id, "refund_amount": "200.00", "reason": "Test voucher"},
        headers=headers,
    )
    cn_id = create_res.json()["id"]

    # 1. Thermal JSON mode
    res_json = client.get(
        f"/api/v1/credit-notes/{cn_id}/thermal",
        params={"mode": "json"},
        headers=headers,
    )
    assert res_json.status_code == 200
    data = res_json.json()
    assert data["credit_note_id"] == cn_id
    assert "thermal_text" in data
    assert "CREDIT NOTE VOUCHER" in data["thermal_text"]

    # 2. Thermal text mode
    res_text = client.get(
        f"/api/v1/credit-notes/{cn_id}/thermal",
        params={"mode": "text"},
        headers=headers,
    )
    assert res_text.status_code == 200
    assert "text/plain" in res_text.headers["content-type"]
    assert "CREDIT NOTE VOUCHER" in res_text.text
    assert "BALANCE DUE" in res_text.text

    # 3. Thermal preview mode (explicit & default) -> 80mm PNG
    res_preview = client.get(
        f"/api/v1/credit-notes/{cn_id}/thermal",
        params={"mode": "preview"},
        headers=headers,
    )
    assert res_preview.status_code == 200
    assert "image/png" in res_preview.headers["content-type"]
    assert res_preview.content.startswith(b"\x89PNG")

    res_default = client.get(
        f"/api/v1/credit-notes/{cn_id}/thermal",
        headers=headers,
    )
    assert res_default.status_code == 200
    assert "image/png" in res_default.headers["content-type"]
    assert res_default.content.startswith(b"\x89PNG")

    # 4. Thermal view mode -> HTML with auto-print
    res_view = client.get(
        f"/api/v1/credit-notes/{cn_id}/thermal",
        params={"mode": "view"},
        headers=headers,
    )
    assert res_view.status_code == 200
    assert "text/html" in res_view.headers["content-type"]
    assert "window.print()" in res_view.text
    assert "CREDIT NOTE VOUCHER" in res_view.text

    # 5. Thermal download mode -> ESC/POS text attachment
    res_download = client.get(
        f"/api/v1/credit-notes/{cn_id}/thermal",
        params={"mode": "download"},
        headers=headers,
    )
    assert res_download.status_code == 200
    assert "text/plain" in res_download.headers["content-type"]
    assert "attachment" in res_download.headers["content-disposition"]
    assert "CREDIT NOTE VOUCHER" in res_download.text

    # 6. Thermal PDF mode -> 80mm roll PDF
    res_pdf = client.get(
        f"/api/v1/credit-notes/{cn_id}/thermal",
        params={"mode": "pdf"},
        headers=headers,
    )
    assert res_pdf.status_code == 200
    assert "application/pdf" in res_pdf.headers["content-type"]
    assert res_pdf.content.startswith(b"%PDF")

    # 7. Thermal HTML mode -> Styled raw HTML
    res_html = client.get(
        f"/api/v1/credit-notes/{cn_id}/thermal",
        params={"mode": "html"},
        headers=headers,
    )
    assert res_html.status_code == 200
    assert "text/html" in res_html.headers["content-type"]
    assert "CREDIT NOTE VOUCHER" in res_html.text


def test_create_credit_note_notes_and_reason_validation(credit_note_setup):
    headers = credit_note_setup["headers"]
    invoice_id = credit_note_setup["invoice_id"]

    # Reject special characters, whitespace abuse, gibberish/keyboard smash, placeholders, and numeric-only in notes
    invalid_notes = [
        "fljgbvjkdfbdkfnbkldgfjgbl;gdfml;blfd;bm; xvv#$lfd",
        "     jfsnglfs;b",
        "  Leading space note",
        "Trailing space note  ",
        "Multiple   spaces in note",
        "Tab\tin note",
        "Customer credit; DROP TABLE credit_notes; --",
        "<script>alert(1)</script>",
        "Credit note $$$ invalid",
        "",
        "   ",
        "ab",
        "123456",
        "string",
        "test",
        "aaaa",
        "kdfbjgbgjkdfbvkjf",
    ]
    for bad_note in invalid_notes:
        resp = client.post(
            "/api/v1/credit-notes",
            json={
                "invoice_id": invoice_id,
                "refund_amount": "10.00",
                "reason": "Partial return",
                "refund_method": "cash",
                "valid_days": 90,
                "notes": bad_note,
            },
            headers=headers,
        )
        assert resp.status_code == 422, f"Expected 422 for notes={bad_note!r}, got {resp.status_code}: {resp.text}"

    # Reject leading/trailing/multiple whitespace and gibberish in reason
    for bad_reason in [
        "  jnfgjk",
        "jnfgjk",
        "  Leading space reason",
        "Trailing space reason  ",
        "Multiple   spaces reason",
        "",
        "   ",
        "kdfbjgbgjkdfbvkjf",
    ]:
        resp = client.post(
            "/api/v1/credit-notes",
            json={
                "invoice_id": invoice_id,
                "refund_amount": "10.00",
                "reason": bad_reason,
                "refund_method": "cash",
                "notes": "Valid exchange note",
            },
            headers=headers,
        )
        assert resp.status_code == 422, f"Expected 422 for reason={bad_reason!r}, got {resp.status_code}: {resp.text}"

    assert client.post(
        "/api/v1/credit-notes",
        json={
            "invoice_id": invoice_id,
            "refund_amount": "10.00",
            "reason": "Damaged seal returned",
            "refund_method": "   ",
            "notes": "Valid exchange note",
        },
        headers=headers,
    ).status_code == 422

    # Valid meaningful notes and reason succeed (201)
    ok_resp = client.post(
        "/api/v1/credit-notes",
        json={
            "invoice_id": invoice_id,
            "refund_amount": "10.00",
            "reason": "Damaged item returned by customer",
            "refund_method": "cash",
            "valid_days": 90,
            "notes": "Issued store credit for damaged bill #102 (10% adjustment)",
        },
        headers=headers,
    )
    assert ok_resp.status_code == 201, ok_resp.text
    assert ok_resp.json()["notes"] == "Issued store credit for damaged bill #102 (10% adjustment)"


def test_credit_note_redeem_order_invoice_and_notes_validation(credit_note_setup):
    headers = credit_note_setup["headers"]
    store_id = credit_note_setup["store_id"]
    product_id = credit_note_setup["product_id"]
    invoice_id = credit_note_setup["invoice_id"]

    # Create two customers + orders/invoices
    cust1 = client.post(
        "/api/v1/customers",
        json={
            "name": "Redeem Owner",
            "phone": "9811122233",
            "address": "101 Main Road, Pune",
            "credit_limit": 0.00,
        },
        headers=headers,
    ).json()
    cust2 = client.post(
        "/api/v1/customers",
        json={
            "name": "Other Customer",
            "phone": "9811122244",
            "address": "102 Main Road, Pune",
            "credit_limit": 0.00,
        },
        headers=headers,
    ).json()

    inv1 = client.post(
        "/api/v1/invoices",
        json={
            "store_id": store_id,
            "customer_id": cust1["id"],
            "same_state": True,
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "500.00", "discount": "0.00"}],
            "payments": [{"payment_mode": "cash", "amount": "590.00"}],
        },
        headers=headers,
    ).json()
    inv2 = client.post(
        "/api/v1/invoices",
        json={
            "store_id": store_id,
            "customer_id": cust2["id"],
            "same_state": True,
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "500.00", "discount": "0.00"}],
            "payments": [{"payment_mode": "cash", "amount": "590.00"}],
        },
        headers=headers,
    ).json()

    # Issue a credit note for cust1's invoice
    cn_res = client.post(
        "/api/v1/credit-notes",
        json={
            "invoice_id": inv1["id"],
            "refund_amount": "200.00",
            "reason": "Damaged product returned",
            "refund_method": "store_credit",
        },
        headers=headers,
    )
    assert cn_res.status_code == 201, cn_res.text
    cn_no = cn_res.json()["credit_note_no"]

    # 1. Non-existent order_id / invoice_id rejected with 404 (prevents FK IntegrityError 500 or wrong link)
    assert client.post(
        "/api/v1/credit-notes/redeem",
        json={"credit_note_no": cn_no, "amount_to_redeem": 10, "order_id": 999999},
        headers=headers,
    ).status_code == 404

    assert client.post(
        "/api/v1/credit-notes/redeem",
        json={"credit_note_no": cn_no, "amount_to_redeem": 10, "invoice_id": 999999},
        headers=headers,
    ).status_code == 404

    # 2. Mismatched invoice_id + order_id rejected with 422
    mismatch_resp = client.post(
        "/api/v1/credit-notes/redeem",
        json={
            "credit_note_no": cn_no,
            "amount_to_redeem": 10,
            "invoice_id": inv1["id"],
            "order_id": inv2["order_id"],
        },
        headers=headers,
    )
    assert mismatch_resp.status_code == 422, mismatch_resp.text

    # 3. Order belonging to a different customer rejected with 422
    diff_cust_resp = client.post(
        "/api/v1/credit-notes/redeem",
        json={
            "credit_note_no": cn_no,
            "amount_to_redeem": 10,
            "order_id": inv2["order_id"],
        },
        headers=headers,
    )
    assert diff_cust_resp.status_code == 422, diff_cust_resp.text

    # 4. Cancelled order rejected with 422
    cancelled_order = client.post(
        "/api/v1/orders",
        json={
            "store_id": store_id,
            "customer_id": cust1["id"],
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "100.00"}],
        },
        headers=headers,
    ).json()
    client.post(f"/api/v1/orders/{cancelled_order['id']}/cancel", headers=headers)
    assert client.post(
        "/api/v1/credit-notes/redeem",
        json={"credit_note_no": cn_no, "amount_to_redeem": 10, "order_id": cancelled_order["id"]},
        headers=headers,
    ).status_code == 422

    # 5. String IDs, placeholder "null" notes, and whitespace notes rejected with 422
    for bad_payload in [
        {"credit_note_no": cn_no, "amount_to_redeem": 10, "order_id": str(inv1["order_id"])},
        {"credit_note_no": cn_no, "amount_to_redeem": 10, "invoice_id": str(inv1["id"])},
        {"credit_note_no": cn_no, "amount_to_redeem": 10, "notes": "null"},
        {"credit_note_no": cn_no, "amount_to_redeem": 10, "notes": "   "},
        {"credit_note_no": cn_no, "amount_to_redeem": 10, "notes": "  Bill adjustment  "},
    ]:
        assert client.post("/api/v1/credit-notes/redeem", json=bad_payload, headers=headers).status_code == 422

    # 6. Valid linked order_id + invoice_id + meaningful notes succeeds (200)
    ok_redeem = client.post(
        "/api/v1/credit-notes/redeem",
        json={
            "credit_note_no": cn_no,
            "amount_to_redeem": 50,
            "invoice_id": inv1["id"],
            "order_id": inv1["order_id"],
            "notes": "Applied towards customer bill settlement",
        },
        headers=headers,
    )
    assert ok_redeem.status_code == 200, ok_redeem.text
    assert Decimal(str(ok_redeem.json()["remaining_balance"])) == Decimal("150.00")

    # Sanity check unused invoice_id still valid when redeemed standalone
    cn_no2 = client.post(
        "/api/v1/credit-notes",
        json={"invoice_id": invoice_id, "refund_amount": "50.00", "reason": "Walk-in return"},
        headers=headers,
    ).json()["credit_note_no"]
    assert client.post(
        "/api/v1/credit-notes/redeem",
        json={"credit_note_no": cn_no2, "amount_to_redeem": 25},
        headers=headers,
    ).status_code == 200


