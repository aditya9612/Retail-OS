from datetime import date, timedelta
from decimal import Decimal
import random
import uuid
import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.fixture
def auth_setup_factory():
    def _create(prefix: str):
        email = f"{prefix}-owner@example.com"
        reg = client.post(
            "/api/v1/auth/register",
            params={
                "tenant_name": f"{prefix.capitalize()} Store",
                "slug": prefix,
                "email": email,
                "admin_name": f"{prefix.capitalize()} Admin",
                "password": "Password123!",
            },
        )
        assert reg.status_code == 200, reg.text

        login = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "Password123!"},
        )
        data = login.json()
        headers = {"Authorization": f"Bearer {data['access_token']}"}
        user_me = client.get("/api/v1/users/me", headers=headers).json()
        return headers, user_me

    return _create


@pytest.fixture
def tenant_a(auth_setup_factory, unique_slug):
    headers, user = auth_setup_factory(f"t-a-{unique_slug}")
    return headers, user


@pytest.fixture
def tenant_b(auth_setup_factory, unique_slug):
    headers, user = auth_setup_factory(f"t-b-{unique_slug}")
    return headers, user


from app.schemas.customer import validate_phone_number


def random_phone():
    while True:
        num = f"9{random.randint(100000000, 999999999)}"
        try:
            validate_phone_number(num)
            return num
        except Exception:
            pass


def random_email(prefix="cust"):
    return f"{prefix}_{uuid.uuid4().hex[:8]}@example.com"


def create_test_customer(
    headers,
    name="Test Customer",
    phone=None,
    email=None,
    address="123 MG Road, Pune",
    birthday="1995-05-15",
    credit_limit=0.00,
):
    if phone is None:
        phone = random_phone()
    payload = {
        "name": name,
        "phone": phone,
        "address": address,
        "birthday": birthday,
        "credit_limit": credit_limit,
    }
    if email:
        payload["email"] = email
    resp = client.post("/api/v1/customers", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_create_customer_valid(tenant_a):
    headers, _ = tenant_a
    phone = random_phone()
    email = random_email("rahul")
    payload = {
        "name": "Rahul Sharma",
        "email": email,
        "phone": phone,
        "address": "123 MG Road, Pune",
        "birthday": "1995-05-15",
        "credit_limit": 5000.00,
    }
    resp = client.post("/api/v1/customers", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["name"] == "Rahul Sharma"
    assert data["phone"] == phone
    assert data["address"] == "123 MG Road, Pune"
    assert data["birthday"] == "1995-05-15"
    assert data["status"] == "active"
    assert data["segment"] == "new"


def test_create_customer_name_validation(tenant_a):
    headers, _ = tenant_a
    base_payload = {
        "phone": random_phone(),
        "email": random_email("name"),
        "address": "123 MG Road, Pune",
        "birthday": "1995-05-15",
        "credit_limit": 0.00,
    }

    # Missing name
    resp = client.post("/api/v1/customers", json=base_payload, headers=headers)
    assert resp.status_code == 422

    # Null name
    resp = client.post("/api/v1/customers", json={**base_payload, "name": None}, headers=headers)
    assert resp.status_code == 422

    # Empty name
    resp = client.post("/api/v1/customers", json={**base_payload, "name": ""}, headers=headers)
    assert resp.status_code == 422

    # Whitespace only name
    resp = client.post("/api/v1/customers", json={**base_payload, "name": "    "}, headers=headers)
    assert resp.status_code == 422

    # Digits only name rejected
    resp = client.post("/api/v1/customers", json={**base_payload, "name": "123456"}, headers=headers)
    assert resp.status_code == 422

    # Special character only name rejected
    resp = client.post("/api/v1/customers", json={**base_payload, "name": "---@#$"}, headers=headers)
    assert resp.status_code == 422

    # Less than 2 characters
    resp = client.post("/api/v1/customers", json={**base_payload, "name": "A"}, headers=headers)
    assert resp.status_code == 422


def test_create_customer_phone_validation(tenant_a):
    headers, _ = tenant_a
    base_payload = {
        "name": "Amit Patel",
        "email": random_email("amit"),
        "address": "Navrangpura, Ahmedabad",
        "birthday": "1992-08-20",
        "credit_limit": 0.00,
    }

    # Missing phone
    resp = client.post("/api/v1/customers", json=base_payload, headers=headers)
    assert resp.status_code == 422

    # Null phone
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": None}, headers=headers)
    assert resp.status_code == 422

    # Empty phone
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": ""}, headers=headers)
    assert resp.status_code == 422

    # Whitespace only phone
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": "          "}, headers=headers)
    assert resp.status_code == 422

    # 11-digit phone rejected
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": "98765432101"}, headers=headers)
    assert resp.status_code == 422

    # 9-digit phone rejected
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": "987654321"}, headers=headers)
    assert resp.status_code == 422

    # Starting with invalid digit (< 6, e.g. 5)
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": "5876543210"}, headers=headers)
    assert resp.status_code == 422

    # Alphabetic in phone
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": "98765abcde"}, headers=headers)
    assert resp.status_code == 422

    # Special characters
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": "9876-54321"}, headers=headers)
    assert resp.status_code == 422

    # Valid phone with leading/trailing whitespace should be stripped and accepted
    p_ws = random_phone()
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": f" {p_ws} "}, headers=headers)
    assert resp.status_code == 201
    assert resp.json()["phone"] == p_ws


def test_create_customer_address_validation(tenant_a):
    headers, _ = tenant_a
    base_payload = {
        "name": "Suresh Kumar",
        "phone": random_phone(),
        "birthday": "1990-01-01",
        "credit_limit": 0.00,
    }

    # Erasing/omitting address from JSON rejected (address is required)
    resp = client.post("/api/v1/customers", json=base_payload, headers=headers)
    assert resp.status_code == 422
    assert "address" in resp.text.lower()

    # Null address rejected
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": random_phone(), "address": None}, headers=headers)
    assert resp.status_code == 422
    assert "address" in resp.text.lower()

    # Empty address string rejected
    resp = client.post("/api/v1/customers", json={**base_payload, "phone": random_phone(), "address": ""}, headers=headers)
    assert resp.status_code == 422

    # Whitespace only address rejected
    resp = client.post("/api/v1/customers", json={**base_payload, "address": "     "}, headers=headers)
    assert resp.status_code == 422

    # 1-character address rejected (e.g. "K")
    resp_1char = client.post("/api/v1/customers", json={**base_payload, "phone": random_phone(), "address": "K"}, headers=headers)
    assert resp_1char.status_code == 422, f"Expected 422 for 1-character address, got {resp_1char.status_code}: {resp_1char.text}"
    assert "address" in resp_1char.text.lower()

    # 2-character address rejected (e.g. "AB")
    resp_2char = client.post("/api/v1/customers", json={**base_payload, "phone": random_phone(), "address": "AB"}, headers=headers)
    assert resp_2char.status_code == 422

    # Purely numeric or repeating address rejected
    resp_num = client.post("/api/v1/customers", json={**base_payload, "phone": random_phone(), "address": "12345"}, headers=headers)
    assert resp_num.status_code == 422

    resp_rep = client.post("/api/v1/customers", json={**base_payload, "phone": random_phone(), "address": "aaaa"}, headers=headers)
    assert resp_rep.status_code == 422

    # Purely special characters address rejected (e.g. "!!!", "@#$%", ",,,,", etc.)
    for bad_spec in ["!!!", "@#$%", ";;;;;;", ",,,,,", "-----", "Pune !!!", "<script>"]:
        resp_spec = client.post("/api/v1/customers", json={**base_payload, "phone": random_phone(), "address": bad_spec}, headers=headers)
        assert resp_spec.status_code == 422, f"Expected 422 for special-character address '{bad_spec}', got {resp_spec.status_code}: {resp_spec.text}"
        assert "address" in resp_spec.text.lower()

    # Valid normal address
    resp = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone(), "address": "Flat 402, Sunshine Heights, Pune - 411001"},
        headers=headers,
    )
    assert resp.status_code == 201
    assert resp.json()["address"] == "Flat 402, Sunshine Heights, Pune - 411001"


def test_create_customer_birthday_validation(tenant_a):
    headers, _ = tenant_a
    base_payload = {
        "name": "Pooja Verma",
        "address": "Bandra West, Mumbai",
        "credit_limit": 0.00,
    }

    # 1. Missing / omitted birthday accepted -> 201 + null
    resp_omitted = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone()},
        headers=headers,
    )
    assert resp_omitted.status_code == 201, resp_omitted.text
    assert resp_omitted.json()["birthday"] is None

    # 2. Explicit empty string birthday "" accepted -> 201 + null
    resp_empty = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone(), "birthday": ""},
        headers=headers,
    )
    assert resp_empty.status_code == 201, resp_empty.text
    assert resp_empty.json()["birthday"] is None

    # 3. Explicit whitespace-only birthday "   " accepted -> 201 + null
    resp_ws = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone(), "birthday": "   "},
        headers=headers,
    )
    assert resp_ws.status_code == 201, resp_ws.text
    assert resp_ws.json()["birthday"] is None

    # 4. Explicit null birthday accepted -> 201 + null
    resp_null = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone(), "birthday": None},
        headers=headers,
    )
    assert resp_null.status_code == 201, resp_null.text
    assert resp_null.json()["birthday"] is None

    # 5. Invalid date format rejected -> 422
    resp_inv = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone(), "birthday": "invalid-date"},
        headers=headers,
    )
    assert resp_inv.status_code == 422

    # 6. Future birthdate rejected -> 422
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    resp_future = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone(), "birthday": tomorrow},
        headers=headers,
    )
    assert resp_future.status_code == 422

    # 6a. Yesterday, today, and underage (<18 years) birthdays rejected -> 422
    today_str = date.today().isoformat()
    yesterday_str = (date.today() - timedelta(days=1)).isoformat()
    underage_str = (date.today().replace(year=date.today().year - 10)).isoformat()
    for bad_recent in (today_str, yesterday_str, underage_str):
        resp_recent = client.post(
            "/api/v1/customers",
            json={**base_payload, "phone": random_phone(), "birthday": bad_recent},
            headers=headers,
        )
        assert resp_recent.status_code == 422, f"Expected 422 for '{bad_recent}', got {resp_recent.status_code}: {resp_recent.text}"
        assert "18 years old" in resp_recent.text

    # 6b. Birthday 226 years ago (e.g. 1800-02-15 from user screenshot) or >120 years in the past rejected -> 422
    resp_ancient = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone(), "birthday": "1800-02-15"},
        headers=headers,
    )
    assert resp_ancient.status_code == 422, resp_ancient.text
    assert "120 years in the past" in resp_ancient.text

    # Birthday 130 years ago rejected -> 422
    ancient_date = (date.today().replace(year=date.today().year - 130)).isoformat()
    resp_ancient_130 = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone(), "birthday": ancient_date},
        headers=headers,
    )
    assert resp_ancient_130.status_code == 422, resp_ancient_130.text

    # 7. Valid past birthday accepted -> 201 + date string
    resp_valid = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone(), "birthday": "1998-11-25"},
        headers=headers,
    )
    assert resp_valid.status_code == 201, resp_valid.text
    assert resp_valid.json()["birthday"] == "1998-11-25"


def test_list_customers_and_tenant_isolation(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    cust_a = create_test_customer(headers_a, name="Tenant A Customer")
    cust_b = create_test_customer(headers_b, name="Tenant B Customer")

    # Tenant A list contains cust_a, but NOT cust_b
    list_a = client.get("/api/v1/customers", headers=headers_a).json()
    ids_a = [c["id"] for c in list_a]
    assert cust_a["id"] in ids_a
    assert cust_b["id"] not in ids_a

    # Tenant B list contains cust_b, but NOT cust_a
    list_b = client.get("/api/v1/customers", headers=headers_b).json()
    ids_b = [c["id"] for c in list_b]
    assert cust_b["id"] in ids_b
    assert cust_a["id"] not in ids_b

    # Search parameter works
    search_resp = client.get("/api/v1/customers", params={"search": "Tenant A"}, headers=headers_a)
    assert search_resp.status_code == 200
    search_ids = [c["id"] for c in search_resp.json()]
    assert cust_a["id"] in search_ids


def test_list_customers_query_param_validation(tenant_a):
    headers, _ = tenant_a

    # Invalid page (0 or negative)
    resp = client.get("/api/v1/customers", params={"page": 0}, headers=headers)
    assert resp.status_code == 422

    resp = client.get("/api/v1/customers", params={"page": -1}, headers=headers)
    assert resp.status_code == 422

    # Invalid page_size (0 or > 100)
    resp = client.get("/api/v1/customers", params={"page_size": 0}, headers=headers)
    assert resp.status_code == 422

    resp = client.get("/api/v1/customers", params={"page_size": 150}, headers=headers)
    assert resp.status_code == 422

    # Invalid status
    resp = client.get("/api/v1/customers", params={"status": "unknown_status"}, headers=headers)
    assert resp.status_code == 422

    # Invalid segment
    resp = client.get("/api/v1/customers", params={"segment": "unknown_seg"}, headers=headers)
    assert resp.status_code == 422

    # Empty / whitespace query parameters
    resp = client.get("/api/v1/customers", params={"name": "   "}, headers=headers)
    assert resp.status_code == 422

    resp = client.get("/api/v1/customers", params={"mobile": "   "}, headers=headers)
    assert resp.status_code == 422

    resp = client.get("/api/v1/customers", params={"search": "   "}, headers=headers)
    assert resp.status_code == 422


def test_customer_stats(tenant_a):
    headers, _ = tenant_a

    # Create customers across segments (2 VIP, 1 Regular with >50000 spend, 1 New)
    create_test_customer(headers, name="Stats Customer Alpha")
    for vip_name in ("Stats VIP Customer One", "Stats VIP Customer Two"):
        vip_res = client.post(
            "/api/v1/customers",
            json={
                "name": vip_name,
                "phone": random_phone(),
                "address": "Baner, Pune",
                "segment": "vip",
                "credit_limit": 5000.00,
            },
            headers=headers,
        )
        assert vip_res.status_code == 201, vip_res.text

    reg_res = client.post(
        "/api/v1/customers",
        json={
            "name": "Stats Regular High Spend",
            "phone": random_phone(),
            "address": "Aundh, Pune",
            "segment": "regular",
            "credit_limit": 5000.00,
        },
        headers=headers,
    )
    assert reg_res.status_code == 201, reg_res.text
    reg_id = reg_res.json()["id"]

    # Simulate high total_spend (> 50000) on a 'regular' customer; must NOT inflate vip_customers
    from app.core.database import SessionLocal
    from app.models.customer import Customer
    db = SessionLocal()
    try:
        reg_obj = db.query(Customer).filter(Customer.id == reg_id).first()
        reg_obj.total_spend = 120000
        db.commit()
    finally:
        db.close()

    customers_resp = client.get("/api/v1/customers", headers=headers)
    customers_count = len(customers_resp.json())

    vip_list_resp = client.get("/api/v1/customers", params={"segment": "vip"}, headers=headers)
    assert vip_list_resp.status_code == 200
    vip_list = vip_list_resp.json()

    reg_list_resp = client.get("/api/v1/customers", params={"segment": "regular"}, headers=headers)
    assert reg_list_resp.status_code == 200
    reg_list = reg_list_resp.json()

    stats_resp = client.get("/api/v1/customers/stats", headers=headers)
    assert stats_resp.status_code == 200
    stats = stats_resp.json()

    assert stats["total_customers"] == customers_count == 4
    assert stats["active_customers"] == 4
    assert stats["vip_customers"] == len(vip_list) == 2
    assert stats["regular_customers"] == len(reg_list) == 1
    assert stats["new_customers"] == 1
    assert stats["active_customers"] + stats["inactive_customers"] + stats["blocked_customers"] == stats["total_customers"]
    assert stats["new_customers"] + stats["regular_customers"] + stats["vip_customers"] == stats["total_customers"]


def test_feedback_crud_and_tenant_isolation(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    cust_a = create_test_customer(headers_a, name="Feedback Cust A")
    cust_b = create_test_customer(headers_b, name="Feedback Cust B")
    tenant_a_id = cust_a["tenant_id"]
    tenant_b_id = cust_b["tenant_id"]

    # 0. Admin customer feedback endpoints (/feedback, /feedback/analytics, /feedback/{customer_id}) must NOT exist
    from app.main import app as fastapi_app
    from pydantic import ValidationError
    from app.core.database import SessionLocal
    from app.core.exceptions import AppException, ConflictException, NotFoundException
    from app.schemas.customer import CustomerFeedbackCreate
    from app.services.customer_service import CustomerService

    openapi_paths = fastapi_app.openapi()["paths"]
    assert "/api/v1/customers/feedback" not in openapi_paths
    assert "/api/v1/customers/feedback/analytics" not in openapi_paths
    assert "/api/v1/customers/feedback/{customer_id}" not in openapi_paths

    removed_post = client.post(
        "/api/v1/customers/feedback",
        json={"customer_id": cust_a["id"], "rating": 5, "comments": "Excellent pos service"},
        headers=headers_a,
    )
    assert removed_post.status_code in (404, 405)
    assert client.get("/api/v1/customers/feedback", headers=headers_a).status_code in (404, 422)
    assert client.get("/api/v1/customers/feedback/analytics", headers=headers_a).status_code == 404
    assert client.get(f"/api/v1/customers/feedback/{cust_a['id']}", headers=headers_a).status_code == 404

    # 1. Customer feedback created via service (used by Storefront) & validated
    db = SessionLocal()
    try:
        svc = CustomerService(db)
        fb_obj = svc.create_feedback(
            tenant_a_id,
            CustomerFeedbackCreate(customer_id=cust_a["id"], rating=5, comments="Excellent pos service"),
        )
        assert fb_obj.customer_id == cust_a["id"]
        assert fb_obj.rating == 5
        assert fb_obj.comments == "Excellent pos service"
        assert fb_obj.feedback is None

        # Create feedback where comments is empty/null and feedback is provided
        fb_nc = svc.create_feedback(
            tenant_a_id,
            CustomerFeedbackCreate(
                customer_id=cust_a["id"],
                rating=5,
                comments="",
                suggestions="Billing thoda fast kara",
                feedback="Overall experience khup chan hota, parat nakki yein.",
            ),
        )
        assert fb_nc.comments is None
        assert fb_nc.feedback == "Overall experience khup chan hota, parat nakki yein."
        assert fb_nc.suggestions == "Billing thoda fast kara"

        # Rating-only feedback (empty optional texts normalized to None)
        fb_ro = svc.create_feedback(
            tenant_a_id,
            CustomerFeedbackCreate(
                customer_id=cust_a["id"],
                rating=5,
                comments="",
                suggestions="",
                feedback="",
            ),
        )
        assert fb_ro.comments is None
        assert fb_ro.feedback is None
        assert fb_ro.suggestions is None
        assert fb_ro.rating == 5

        # Cross-tenant customer rejected with 404 NotFoundException
        with pytest.raises(NotFoundException):
            svc.create_feedback(
                tenant_b_id,
                CustomerFeedbackCreate(customer_id=cust_a["id"], rating=4, comments="Cross tenant test"),
            )

        # Missing / invalid customer_id rejected with 422 AppException
        with pytest.raises(AppException) as exc_missing:
            svc.create_feedback(
                tenant_a_id,
                CustomerFeedbackCreate(customer_id=None, rating=5, comments="Missing customer id"),
            )
        assert exc_missing.value.status_code == 422

        # Non-existent customer_id & non-existent invoice_id -> 404 NotFoundException
        with pytest.raises(NotFoundException):
            svc.create_feedback(
                tenant_a_id,
                CustomerFeedbackCreate(customer_id=999999, rating=5, comments="Non exist customer"),
            )
        with pytest.raises(NotFoundException):
            svc.create_feedback(
                tenant_a_id,
                CustomerFeedbackCreate(customer_id=cust_a["id"], invoice_id=999999, rating=5, comments="Non exist invoice"),
            )
    finally:
        db.close()

    # 2. Reject random junk / symbols spam / boolean rating / negative IDs in CustomerFeedbackCreate
    junk_samples = ["!@#$%", "13456", "ppppp", "----", "{{{}}}", "+++", "[[]]", "///", "|||", "\\\\\\", "null", "string"]
    for junk in junk_samples:
        with pytest.raises(ValidationError):
            CustomerFeedbackCreate(customer_id=cust_a["id"], rating=5, feedback=junk)
        with pytest.raises(ValidationError):
            CustomerFeedbackCreate(customer_id=cust_a["id"], rating=5, comments=junk)
        with pytest.raises(ValidationError):
            CustomerFeedbackCreate(customer_id=cust_a["id"], rating=5, suggestions=junk)

    for bad_rating in (True, False, 0, 6, 3.5, "abc"):
        with pytest.raises(ValidationError):
            CustomerFeedbackCreate(customer_id=cust_a["id"], rating=bad_rating, comments="Valid comment text")

    with pytest.raises(ValidationError):
        CustomerFeedbackCreate(customer_id=-5, rating=5, comments="Invalid id test")

    # 3. Verify feedback persisted for Storefront / DB layer without Admin feedback endpoints
    db = SessionLocal()
    try:
        from app.models.customer import CustomerFeedback
        saved_count = (
            db.query(CustomerFeedback)
            .filter(CustomerFeedback.customer_id == cust_a["id"])
            .count()
        )
        assert saved_count == 3
    finally:
        db.close()


def test_wallet_credit_and_debit_response_and_validation(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    cust = create_test_customer(headers_a, name="Wallet Customer")

    ref_cr = str(random.randint(10000000, 99999999))
    ref_db = str(random.randint(10000000, 99999999))

    # Credit wallet: response must include id, reference_no, remarks, amount, balance
    credit_payload = {
        "customer_id": cust["id"],
        "amount": 500.0,
        "reference_no": ref_cr,
        "remarks": "Loyalty bonus credited",
    }
    credit_resp = client.post("/api/v1/customers/wallet/credit", json=credit_payload, headers=headers_a)
    assert credit_resp.status_code == 200, credit_resp.text
    cdata = credit_resp.json()
    assert "id" in cdata
    assert cdata["customer_id"] == cust["id"]
    assert cdata["amount"] == 500.0
    assert cdata["reference_no"] == ref_cr
    assert cdata["remarks"] == "Loyalty bonus credited"
    assert cdata["balance"] == 500.0

    # Debit wallet: response must include id, reference_no, remarks, amount, updated balance
    debit_payload = {
        "customer_id": cust["id"],
        "amount": 200.0,
        "reference_no": ref_db,
        "remarks": "Redeemed for bill",
    }
    debit_resp = client.post("/api/v1/customers/wallet/debit", json=debit_payload, headers=headers_a)
    assert debit_resp.status_code == 200, debit_resp.text
    ddata = debit_resp.json()
    assert "id" in ddata
    assert ddata["amount"] == 200.0
    assert ddata["reference_no"] == ref_db
    assert ddata["remarks"] == "Redeemed for bill"
    assert ddata["balance"] == 300.0

    # Duplicate reference_no rejected with 409 Conflict
    dup_resp = client.post("/api/v1/customers/wallet/credit", json=credit_payload, headers=headers_a)
    assert dup_resp.status_code == 409

    # Valid alphanumeric reference_no such as "REF12345" accepted
    valid_ref_payload = {
        "customer_id": cust["id"],
        "amount": 150.0,
        "reference_no": f"REF{random.randint(10000, 99999)}",
        "remarks": "Alphanumeric ref credit",
    }
    valid_ref_resp = client.post("/api/v1/customers/wallet/credit", json=valid_ref_payload, headers=headers_a)
    assert valid_ref_resp.status_code == 200, valid_ref_resp.text
    assert valid_ref_resp.json()["reference_no"] == valid_ref_payload["reference_no"]

    # Reject unwanted extra field "reason" in Credit and Debit (extra="forbid")
    res_credit_reason = client.post(
        "/api/v1/customers/wallet/credit",
        json={**credit_payload, "reference_no": f"REF{random.randint(10000, 99999)}", "reason": "Bonus payout"},
        headers=headers_a,
    )
    assert res_credit_reason.status_code == 422, "Credit must reject 'reason' field"

    res_debit_reason = client.post(
        "/api/v1/customers/wallet/debit",
        json={**debit_payload, "reference_no": f"REF{random.randint(10000, 99999)}", "reason": "Bill deduction"},
        headers=headers_a,
    )
    assert res_debit_reason.status_code == 422, "Debit must reject 'reason' field"

    # Customer ID validation: 0, negative, string, non-existing
    assert client.post(
        "/api/v1/customers/wallet/credit",
        json={**credit_payload, "customer_id": 0, "reference_no": f"REF{random.randint(10000, 99999)}"},
        headers=headers_a,
    ).status_code == 422

    assert client.post(
        "/api/v1/customers/wallet/credit",
        json={**credit_payload, "customer_id": -1, "reference_no": f"REF{random.randint(10000, 99999)}"},
        headers=headers_a,
    ).status_code == 422

    assert client.post(
        "/api/v1/customers/wallet/credit",
        json={**credit_payload, "customer_id": str(cust["id"]), "reference_no": f"REF{random.randint(10000, 99999)}"},
        headers=headers_a,
    ).status_code == 422

    assert client.post(
        "/api/v1/customers/wallet/credit",
        json={**credit_payload, "customer_id": 999999, "reference_no": f"REF{random.randint(10000, 99999)}"},
        headers=headers_a,
    ).status_code == 404

    # Amount validation: 0, negative, string numbers ("500", "100.00"), boolean, non-numeric
    for bad_amt in (0, -100.0, "500", "100.00", "0", "-100.00", "abc", True, False):
        assert client.post(
            "/api/v1/customers/wallet/credit",
            json={**credit_payload, "amount": bad_amt, "reference_no": f"REF{random.randint(10000, 99999)}"},
            headers=headers_a,
        ).status_code == 422, f"Credit must reject amount={bad_amt!r}"
        assert client.post(
            "/api/v1/customers/wallet/debit",
            json={**debit_payload, "amount": bad_amt, "reference_no": f"REF{random.randint(10000, 99999)}"},
            headers=headers_a,
        ).status_code == 422, f"Debit must reject amount={bad_amt!r}"

    # Alphabetic reference_no rejected (ABC, RANDOM, TEST, HELLO, string, abc, CR#12)
    for invalid_ref in ["ABC", "RANDOM", "TEST", "HELLO", "string", "abc", "CR#12"]:
        res = client.post(
            "/api/v1/customers/wallet/credit",
            json={**credit_payload, "reference_no": invalid_ref},
            headers=headers_a,
        )
        assert res.status_code == 422, f"Failed for reference_no={invalid_ref}"

    # Empty reference_no rejected
    empty_ref = {
        "customer_id": cust["id"],
        "amount": 100.0,
        "reference_no": "   ",
        "remarks": "Valid remarks",
    }
    assert client.post("/api/v1/customers/wallet/credit", json=empty_ref, headers=headers_a).status_code == 422

    # Null reference_no rejected
    null_ref = {
        "customer_id": cust["id"],
        "amount": 100.0,
        "reference_no": None,
        "remarks": "Valid remarks",
    }
    assert client.post("/api/v1/customers/wallet/credit", json=null_ref, headers=headers_a).status_code == 422

    # Remarks: empty, whitespace rejected; omitted, null accepted (optional per P1 schema)
    ref_new = str(random.randint(10000000, 99999999))
    assert client.post(
        "/api/v1/customers/wallet/credit",
        json={"customer_id": cust["id"], "amount": 100.0, "reference_no": ref_new, "remarks": ""},
        headers=headers_a,
    ).status_code == 422

    assert client.post(
        "/api/v1/customers/wallet/credit",
        json={"customer_id": cust["id"], "amount": 100.0, "reference_no": f"REF{random.randint(10000, 99999)}", "remarks": "   "},
        headers=headers_a,
    ).status_code == 422

    assert client.post(
        "/api/v1/customers/wallet/credit",
        json={"customer_id": cust["id"], "amount": 100.0, "reference_no": f"REF{random.randint(10000, 99999)}", "remarks": None},
        headers=headers_a,
    ).status_code == 200

    assert client.post(
        "/api/v1/customers/wallet/credit",
        json={"customer_id": cust["id"], "amount": 100.0, "reference_no": f"REF{random.randint(10000, 99999)}"},
        headers=headers_a,
    ).status_code == 200

    # Insufficient debit
    over_debit = {
        "customer_id": cust["id"],
        "amount": 1000.0,
        "reference_no": str(random.randint(10000000, 99999999)),
        "remarks": "Over limit",
    }
    over_resp = client.post("/api/v1/customers/wallet/debit", json=over_debit, headers=headers_a)
    assert over_resp.status_code == 400

    # Tenant isolation: Tenant B cannot credit Tenant A's customer
    new_credit = {**credit_payload, "reference_no": str(random.randint(10000000, 99999999))}
    assert client.post("/api/v1/customers/wallet/credit", json=new_credit, headers=headers_b).status_code == 404


def test_birthday_endpoint_no_500(tenant_a):
    headers, _ = tenant_a
    today_d = date.today()
    yesterday_d = today_d - timedelta(days=1)
    try:
        today = today_d.replace(year=today_d.year - 25).isoformat()
    except ValueError:
        today = today_d.replace(year=today_d.year - 25, day=28).isoformat()
    try:
        yesterday = yesterday_d.replace(year=yesterday_d.year - 25).isoformat()
    except ValueError:
        yesterday = yesterday_d.replace(year=yesterday_d.year - 25, day=28).isoformat()

    # Customer with birthday today (25 years ago)
    create_test_customer(headers, name="Birthday Boy", birthday=today)
    # Customer with birthday yesterday (25 years ago)
    create_test_customer(headers, name="Birthday Yesterday", birthday=yesterday)

    # 1. Default (no params) -> today's IST birthdays only
    resp = client.get("/api/v1/customers/birthdays", headers=headers)
    assert resp.status_code == 200, resp.text
    b_customers = resp.json()
    assert isinstance(b_customers, list)
    assert any(c["name"] == "Birthday Boy" for c in b_customers)
    assert not any(c["name"] == "Birthday Yesterday" for c in b_customers)

    # 2. Month-only filter -> returns birthdays across that month
    resp_month = client.get(f"/api/v1/customers/birthdays?month={today_d.month}", headers=headers)
    assert resp_month.status_code == 200
    assert isinstance(resp_month.json(), list)
    assert any(c["name"] == "Birthday Boy" for c in resp_month.json())

    # 3. Specific month + day with no matching customers -> clear dated empty message
    empty_month = 1 if today_d.month != 1 else 2
    empty_res = client.get(f"/api/v1/customers/birthdays?month={empty_month}&day=15", headers=headers)
    assert empty_res.status_code == 200
    empty_body = empty_res.json()
    assert empty_body["success"] is True
    assert empty_body["data"] == []
    assert f"15/{empty_month:02d}" in empty_body["message"]

    # 4. Day without month rejected with 422
    day_only_res = client.get("/api/v1/customers/birthdays?day=23", headers=headers)
    assert day_only_res.status_code == 422

    # 5. Invalid calendar dates (e.g. Feb 30, Apr 31) and out-of-range values rejected with 422
    for bad_query in (
        "month=2&day=30",
        "month=2&day=31",
        "month=4&day=31",
        "month=6&day=31",
        "month=9&day=31",
        "month=11&day=31",
        "month=0",
        "month=13",
        "month=5&day=0",
        "month=5&day=32",
    ):
        bad_res = client.get(f"/api/v1/customers/birthdays?{bad_query}", headers=headers)
        assert bad_res.status_code == 422, f"Expected 422 for {bad_query}, got {bad_res.status_code}"


def test_referrals_endpoint_no_500(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    cust1 = create_test_customer(headers_a, name="Referrer")
    cust2 = create_test_customer(headers_a, name="Referred")
    cust_b = create_test_customer(headers_b, name="Tenant B Cust")

    # Valid referral (No 500!)
    ref_resp = client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": cust1["id"], "referred_customer_id": cust2["id"]},
        headers=headers_a,
    )
    assert ref_resp.status_code == 200, ref_resp.text
    data = ref_resp.json()
    assert "referral_code" in data
    assert data["customer_id"] == cust1["id"]

    # Duplicate referral rejected with 409
    dup_ref = client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": cust1["id"], "referred_customer_id": cust2["id"]},
        headers=headers_a,
    )
    assert dup_ref.status_code == 409

    # Self referral rejected with 422
    self_ref = client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": cust1["id"], "referred_customer_id": cust1["id"]},
        headers=headers_a,
    )
    assert self_ref.status_code == 422

    # Non-existing referred customer
    non_exist_ref = client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": cust1["id"], "referred_customer_id": 999999},
        headers=headers_a,
    )
    assert non_exist_ref.status_code == 404

    # Cross-tenant referral rejected
    cross_ref = client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": cust1["id"], "referred_customer_id": cust_b["id"]},
        headers=headers_a,
    )
    assert cross_ref.status_code == 404


def test_referral_code_validation_and_redemption(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    cust1 = create_test_customer(headers_a, name="Ref Owner")
    cust2 = create_test_customer(headers_a, name="Ref Friend One")
    cust3 = create_test_customer(headers_a, name="Ref Friend Two")
    cust_b1 = create_test_customer(headers_b, name="Tenant B Owner")

    # 1. Fake / non-existent referral code passed while referring -> 422 (no free bonus!)
    fake_ref = client.post(
        "/api/v1/customers/referrals",
        json={
            "customer_id": cust1["id"],
            "referred_customer_id": cust2["id"],
            "referral_code": "CHUKICHA999",
        },
        headers=headers_a,
    )
    assert fake_ref.status_code == 422, fake_ref.text

    # 2. Invalid format / placeholder referral codes -> 422
    for bad_code in ("", "   ", "test", "string", "invalid", "12345", "AAAA", "AB", "BAD@123", "-REF123", "REF__123"):
        bad_resp = client.post(
            "/api/v1/customers/referrals",
            json={"customer_id": cust1["id"], "referral_code": bad_code},
            headers=headers_a,
        )
        assert bad_resp.status_code == 422, f"Expected 422 for code={bad_code!r}, got {bad_resp.status_code}"

    # 3. Missing / strict invalid customer_id or referred_customer_id -> 422
    assert client.post("/api/v1/customers/referrals", json={}, headers=headers_a).status_code == 422
    assert client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": str(cust1["id"])},
        headers=headers_a,
    ).status_code == 422
    assert client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": cust1["id"], "referred_customer_id": str(cust2["id"])},
        headers=headers_a,
    ).status_code == 422

    # 4. Generate a valid custom invite code (no referred_customer_id -> reward_amount == 0)
    invite_code = f"SAVE-{uuid.uuid4().hex[:6].upper()}"
    gen_resp = client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": cust1["id"], "referral_code": invite_code.lower()},
        headers=headers_a,
    )
    assert gen_resp.status_code == 200, gen_resp.text
    gen_data = gen_resp.json()
    assert gen_data["referral_code"] == invite_code
    assert gen_data["reward_amount"] == 0
    assert gen_data["referred_customer_id"] is None

    # 5. Cross-tenant code cannot be redeemed in tenant_a -> 422
    tb_code = f"TBCODE-{uuid.uuid4().hex[:6].upper()}"
    tb_gen = client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": cust_b1["id"], "referral_code": tb_code},
        headers=headers_b,
    )
    assert tb_gen.status_code == 200, tb_gen.text
    assert client.post(
        "/api/v1/customers/referrals",
        json={
            "customer_id": cust1["id"],
            "referred_customer_id": cust2["id"],
            "referral_code": tb_code,
        },
        headers=headers_a,
    ).status_code == 422

    # 6. Referrer mismatch: cust3 owns code, cust1 tries to claim with it -> 422
    c3_code = f"C3CODE-{uuid.uuid4().hex[:6].upper()}"
    assert client.post(
        "/api/v1/customers/referrals",
        json={"customer_id": cust3["id"], "referral_code": c3_code},
        headers=headers_a,
    ).status_code == 200
    assert client.post(
        "/api/v1/customers/referrals",
        json={
            "customer_id": cust1["id"],
            "referred_customer_id": cust2["id"],
            "referral_code": c3_code,
        },
        headers=headers_a,
    ).status_code == 422

    # 7. Valid invite code redeemed by cust2 -> 200 and reward_amount == 100
    redeem_resp = client.post(
        "/api/v1/customers/referrals",
        json={
            "customer_id": cust1["id"],
            "referred_customer_id": cust2["id"],
            "referral_code": invite_code,
        },
        headers=headers_a,
    )
    assert redeem_resp.status_code == 200, redeem_resp.text
    redeem_data = redeem_resp.json()
    assert redeem_data["referral_code"] == invite_code
    assert redeem_data["referred_customer_id"] == cust2["id"]
    assert redeem_data["reward_amount"] == 100

    # 8. Already-used invite code cannot be reused for cust3 -> 409
    reuse_resp = client.post(
        "/api/v1/customers/referrals",
        json={
            "customer_id": cust1["id"],
            "referred_customer_id": cust3["id"],
            "referral_code": invite_code,
        },
        headers=headers_a,
    )
    assert reuse_resp.status_code == 409, reuse_resp.text

    # 9. Already-referred customer (cust2) cannot be referred again by cust3 -> 409
    double_referred = client.post(
        "/api/v1/customers/referrals",
        json={
            "customer_id": cust3["id"],
            "referred_customer_id": cust2["id"],
            "referral_code": c3_code,
        },
        headers=headers_a,
    )
    assert double_referred.status_code == 409, double_referred.text


def test_customer_notes_and_created_by(tenant_a, tenant_b):
    headers_a, user_a = tenant_a
    headers_b, _ = tenant_b

    cust = create_test_customer(headers_a, name="Notes Customer")

    # Create note: created_by must match user_a['id'] and not be None
    note_resp = client.post(
        "/api/v1/customers/notes",
        json={"customer_id": cust["id"], "note": "Customer paid ₹500 for order #123. Order is ready at 5:00 PM!"},
        headers=headers_a,
    )
    assert note_resp.status_code == 200, note_resp.text
    note_data = note_resp.json()
    assert note_data["created_by"] is not None
    assert note_data["created_by"] == user_a["id"]
    assert note_data["note"] == "Customer paid ₹500 for order #123. Order is ready at 5:00 PM!"

    # Missing note rejected
    assert client.post(
        "/api/v1/customers/notes",
        json={"customer_id": cust["id"]},
        headers=headers_a,
    ).status_code == 422

    # Customer ID validation on create note: reject strings ("1", "abc"), booleans, float, null, missing, <= 0
    for bad_cid in (str(cust["id"]), "1", "abc", True, False, 1.5, 0, -1, None):
        cid_resp = client.post(
            "/api/v1/customers/notes",
            json={"customer_id": bad_cid, "note": "Valid customer follow-up note."},
            headers=headers_a,
        )
        assert cid_resp.status_code == 422, f"Expected 422 for customer_id={bad_cid!r}, got {cid_resp.status_code}"

    assert client.post(
        "/api/v1/customers/notes",
        json={"note": "Valid customer follow-up note."},
        headers=headers_a,
    ).status_code == 422

    # Null note rejected
    assert client.post(
        "/api/v1/customers/notes",
        json={"customer_id": cust["id"], "note": None},
        headers=headers_a,
    ).status_code == 422

    # Empty note rejected
    assert client.post(
        "/api/v1/customers/notes",
        json={"customer_id": cust["id"], "note": ""},
        headers=headers_a,
    ).status_code == 422

    # Whitespace note rejected
    assert client.post(
        "/api/v1/customers/notes",
        json={"customer_id": cust["id"], "note": "   "},
        headers=headers_a,
    ).status_code == 422

    # Dangerous script injection in note rejected
    for payload in ["<script>alert(1)</script>", "javascript:alert(1)", "<img onerror=alert(1)>", "<iframe src='evil.com'>"]:
        xss_resp = client.post(
            "/api/v1/customers/notes",
            json={"customer_id": cust["id"], "note": payload},
            headers=headers_a,
        )
        assert xss_resp.status_code == 422, f"Failed to reject XSS: {payload}"

    # Numerical spam and decimal point dominance rejected (Image 1 fix)
    unlimited_num_note = "A@5.16785124192817242117818187168761668544154545414565678587668688668464562246564168764145444141414144585785788564541224125363526585798754141212212142424"
    assert client.post(
        "/api/v1/customers/notes",
        json={"customer_id": cust["id"], "note": unlimited_num_note},
        headers=headers_a,
    ).status_code == 422, "Excessive digits/decimals in note must be rejected"

    # Dummy test phrase and repeating question marks rejected (Image 2 fix)
    assert client.post(
        "/api/v1/customers/notes",
        json={"customer_id": cust["id"], "note": "NOTE IS NOT REQUIRED?????"},
        headers=headers_a,
    ).status_code == 422, "Dummy phrase and repeating question marks must be rejected"

    # Repeating question marks rejected
    assert client.post(
        "/api/v1/customers/notes",
        json={"customer_id": cust["id"], "note": "Customer wants delivery Sunday???"},
        headers=headers_a,
    ).status_code == 422, "Repeating ??? must be rejected"

    # Invalid customer ID (<= 0)
    inv_resp = client.get("/api/v1/customers/notes", params={"customer_id": 0}, headers=headers_a)
    assert inv_resp.status_code == 422

    # Non-existing customer ID
    assert client.get("/api/v1/customers/notes", params={"customer_id": 999999}, headers=headers_a).status_code == 404

    # Cross-tenant get notes by query and path
    assert client.get("/api/v1/customers/notes", params={"customer_id": cust["id"]}, headers=headers_b).status_code == 404
    assert client.get(f"/api/v1/customers/notes/{cust['id']}", headers=headers_b).status_code == 404


def test_export_directory_parameters(tenant_a):
    headers, _ = tenant_a

    # Missing parameters must return 422
    assert client.get("/api/v1/customers/export-directory", headers=headers).status_code == 422
    assert client.get("/api/v1/customers/export-directory", params={"status": "all"}, headers=headers).status_code == 422
    assert client.get("/api/v1/customers/export-directory", params={"format": "excel"}, headers=headers).status_code == 422
    assert client.get("/api/v1/customers/export-directory", params={"format": "pdf"}, headers=headers).status_code == 422

    # Valid combinations succeed
    resp_all_excel = client.get("/api/v1/customers/export-directory", params={"status": "all", "format": "excel"}, headers=headers)
    assert resp_all_excel.status_code == 200
    assert resp_all_excel.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    resp_act_excel = client.get("/api/v1/customers/export-directory", params={"status": "active", "format": "excel"}, headers=headers)
    assert resp_act_excel.status_code == 200
    assert resp_act_excel.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    resp_inact_pdf = client.get("/api/v1/customers/export-directory", params={"status": "inactive", "format": "pdf"}, headers=headers)
    assert resp_inact_pdf.status_code == 200
    assert resp_inact_pdf.headers["content-type"] == "application/pdf"

    # Explicit empty parameter rejected
    resp_empty = client.get("/api/v1/customers/export-directory", params={"status": "", "format": "excel"}, headers=headers)
    assert resp_empty.status_code == 422

    resp_ws = client.get("/api/v1/customers/export-directory", params={"status": "   ", "format": "excel"}, headers=headers)
    assert resp_ws.status_code == 422

    resp_fmt_empty = client.get("/api/v1/customers/export-directory", params={"status": "all", "format": ""}, headers=headers)
    assert resp_fmt_empty.status_code == 422

    resp_fmt_ws = client.get("/api/v1/customers/export-directory", params={"status": "all", "format": "   "}, headers=headers)
    assert resp_fmt_ws.status_code == 422

    # Invalid status & format
    assert client.get("/api/v1/customers/export-directory", params={"status": "abc", "format": "excel"}, headers=headers).status_code == 422
    assert client.get("/api/v1/customers/export-directory", params={"status": "pending", "format": "excel"}, headers=headers).status_code == 422
    assert client.get("/api/v1/customers/export-directory", params={"status": "all", "format": "csv"}, headers=headers).status_code == 422
    assert client.get("/api/v1/customers/export-directory", params={"status": "all", "format": "word"}, headers=headers).status_code == 422
    assert client.get("/api/v1/customers/export-directory", params={"status": "all", "format": "xlsx"}, headers=headers).status_code == 422

    # Preview mode must return inline visual PNG preview for BOTH excel and pdf
    for fmt in ("excel", "pdf"):
        prev_resp = client.get(
            "/api/v1/customers/export-directory",
            params={"status": "all", "format": fmt, "mode": "preview"},
            headers=headers,
        )
        assert prev_resp.status_code == 200, prev_resp.text
        assert prev_resp.headers["content-type"] == "image/png"
        assert "inline" in prev_resp.headers.get("content-disposition", "")
        assert prev_resp.headers.get("x-document-preview-type") == "Visual-PNG-Preview"
        assert prev_resp.content.startswith(b"\x89PNG")

    # Download mode returns file attachment
    dl_excel = client.get(
        "/api/v1/customers/export-directory",
        params={"status": "all", "format": "excel", "mode": "download"},
        headers=headers,
    )
    assert dl_excel.status_code == 200
    assert dl_excel.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert "attachment" in dl_excel.headers.get("content-disposition", "")

    dl_pdf = client.get(
        "/api/v1/customers/export-directory",
        params={"status": "all", "format": "pdf", "mode": "download"},
        headers=headers,
    )
    assert dl_pdf.status_code == 200
    assert dl_pdf.headers["content-type"] == "application/pdf"
    assert "attachment" in dl_pdf.headers.get("content-disposition", "")

    # Preview mode with populated customers returns PNG preview
    create_test_customer(headers, name="Preview Export Customer")
    pop_prev = client.get(
        "/api/v1/customers/export-directory",
        params={"status": "active", "format": "excel", "mode": "preview"},
        headers=headers,
    )
    assert pop_prev.status_code == 200
    assert pop_prev.headers["content-type"] == "image/png"
    assert pop_prev.content.startswith(b"\x89PNG")

    # Invalid mode values rejected with 422
    for bad_mode in ("", "   ", "view", "inline", "PREVIEW", "abc"):
        assert client.get(
            "/api/v1/customers/export-directory",
            params={"status": "all", "format": "excel", "mode": bad_mode},
            headers=headers,
        ).status_code == 422


def test_update_customer_validation(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b
    cust = create_test_customer(headers_a, name="Original Name", birthday="1992-02-02")

    # 1. Normal string placeholder "string" rejected on all normal fields
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"name": "string"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"email": "string"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"phone": "string"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"address": "string"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"gstin": "string"}, headers=headers_a).status_code == 422

    # 2. Empty, whitespace, null rejected on normal fields
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"name": ""}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"name": "   "}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"name": None}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"name": "1234567"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"name": "!@#$%^"}, headers=headers_a).status_code == 422

    assert client.put(f"/api/v1/customers/{cust['id']}", json={"email": ""}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"email": "   "}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"email": None}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"email": "not-an-email"}, headers=headers_a).status_code == 422

    assert client.put(f"/api/v1/customers/{cust['id']}", json={"phone": ""}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"phone": "   "}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"phone": None}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"phone": "abc"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"phone": "12345"}, headers=headers_a).status_code == 422

    assert client.put(f"/api/v1/customers/{cust['id']}", json={"address": ""}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"address": "   "}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"address": None}, headers=headers_a).status_code == 422

    assert client.put(f"/api/v1/customers/{cust['id']}", json={"gstin": ""}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"gstin": "   "}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"gstin": None}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"gstin": "INVALIDGSTIN123"}, headers=headers_a).status_code == 422

    # 3. Birthday validation: placeholder, invalid, future, or >120 years in past rejected
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": "string"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": "15-05-1995"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": "abc"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": "1995-99-99"}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": tomorrow}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": "1800-02-15"}, headers=headers_a).status_code == 422

    # 4. Birthday optional: omitted leaves existing birthday unchanged
    resp_omit = client.put(f"/api/v1/customers/{cust['id']}", json={"name": "Omit Birthday Name"}, headers=headers_a)
    assert resp_omit.status_code == 200
    assert resp_omit.json()["name"] == "Omit Birthday Name"
    assert resp_omit.json()["birthday"] == "1992-02-02"

    # 5. Birthday valid adult past date accepted; today/yesterday rejected
    resp_valid = client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": "1995-05-15"}, headers=headers_a)
    assert resp_valid.status_code == 200
    assert resp_valid.json()["birthday"] == "1995-05-15"

    today_str = date.today().isoformat()
    yesterday_str = (date.today() - timedelta(days=1)).isoformat()
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": today_str}, headers=headers_a).status_code == 422
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": yesterday_str}, headers=headers_a).status_code == 422

    # 6. Birthday null, empty, whitespace clears to None
    resp_null = client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": None}, headers=headers_a)
    assert resp_null.status_code == 200
    assert resp_null.json()["birthday"] is None

    # Reset birthday
    client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": "1990-01-01"}, headers=headers_a)

    resp_empty = client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": ""}, headers=headers_a)
    assert resp_empty.status_code == 200
    assert resp_empty.json()["birthday"] is None

    # Reset birthday
    client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": "1990-01-01"}, headers=headers_a)

    resp_ws = client.put(f"/api/v1/customers/{cust['id']}", json={"birthday": "   "}, headers=headers_a)
    assert resp_ws.status_code == 200
    assert resp_ws.json()["birthday"] is None

    # 7. Non-existing customer and cross-tenant isolation
    assert client.put("/api/v1/customers/999999", json={"name": "Ghost User"}, headers=headers_a).status_code == 404
    assert client.put(f"/api/v1/customers/{cust['id']}", json={"name": "Tenant Attack"}, headers=headers_b).status_code == 404

    # 8. Confirm PATCH route is NOT added (returns 405 Method Not Allowed)
    patch_res = client.patch(f"/api/v1/customers/{cust['id']}", json={"name": "Patch Name"}, headers=headers_a)
    assert patch_res.status_code == 405, "PATCH route must not be added"


def test_loyalty_earn_and_null_points(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    cust = create_test_customer(headers_a, name="Loyalty Cust")

    # Earn loyalty points (Must not 500 even when customer has initial points 0 or None!)
    resp = client.post(
        "/api/v1/customers/loyalty/earn",
        json={"customer_id": cust["id"], "points": 150, "reason": "Purchase reward"},
        headers=headers_a,
    )
    assert resp.status_code == 200, resp.text
    ldata = resp.json()
    assert ldata["points_earned"] == 150
    assert ldata["balance_points"] == 150
    assert ldata["reason"] == "Purchase reward" 

    # Cross tenant customer earn rejected
    cross_resp = client.post(
        "/api/v1/customers/loyalty/earn",
        json={"customer_id": cust["id"], "points": 50, "reason": "Bonus points"},
        headers=headers_b,
    )
    assert cross_resp.status_code == 404

    # Non-existing invoice rejected
    assert client.post(
        "/api/v1/customers/loyalty/earn",
        json={"customer_id": cust["id"], "points": 50, "invoice_id": 999999, "reason": "Invoice points"},
        headers=headers_a,
    ).status_code == 404

    # Redeem loyalty points
    redeem_resp = client.post(
        "/api/v1/customers/loyalty/redeem",
        json={"customer_id": cust["id"], "points": 50},
        headers=headers_a,
    )
    assert redeem_resp.status_code == 200
    assert redeem_resp.json()["balance_points"] == 100

    # Over redeem rejected with 400
    over_resp = client.post(
        "/api/v1/customers/loyalty/redeem",
        json={"customer_id": cust["id"], "points": 500},
        headers=headers_a,
    )
    assert over_resp.status_code == 400


def test_notifications_sms_and_whatsapp(tenant_a):
    headers, _ = tenant_a
    cust = create_test_customer(headers, name="Notification Cust")

    # SMS notification with lowercase "sms" normalized to "SMS"
    sms_resp = client.post(
        "/api/v1/customers/notifications/sms",
        json={"customer_id": cust["id"], "communication_type": "sms", "message": "Your OTP is 123456"},
        headers=headers,
    )
    assert sms_resp.status_code == 200, sms_resp.text
    sms_data = sms_resp.json()
    assert sms_data["communication_type"] == "SMS"
    assert sms_data["message"] == "Your OTP is 123456"

    # GET /notifications/sms
    get_sms = client.get("/api/v1/customers/notifications/sms", headers=headers)
    assert get_sms.status_code == 200
    assert len(get_sms.json()) >= 1

    # WhatsApp notification with lowercase "whatsapp"
    wa_resp = client.post(
        "/api/v1/customers/notifications/whatsapp",
        json={"customer_id": cust["id"], "communication_type": "whatsapp", "message": "Your order is confirmed"},
        headers=headers,
    )
    assert wa_resp.status_code == 200, wa_resp.text
    wa_data = wa_resp.json()
    assert wa_data["communication_type"] == "WHATSAPP"
    assert wa_data["message"] == "Your order is confirmed"

    # GET /notifications/whatsapp
    get_wa = client.get("/api/v1/customers/notifications/whatsapp", headers=headers)
    assert get_wa.status_code == 200
    assert len(get_wa.json()) >= 1

    # WhatsApp endpoint MUST NOT silently convert EMAIL to WHATSAPP -> must return 422
    wa_email = client.post(
        "/api/v1/customers/notifications/whatsapp",
        json={"customer_id": cust["id"], "communication_type": "EMAIL", "message": "Email message"},
        headers=headers,
    )
    assert wa_email.status_code == 422

    # WhatsApp endpoint rejects SMS -> 422
    wa_sms = client.post(
        "/api/v1/customers/notifications/whatsapp",
        json={"customer_id": cust["id"], "communication_type": "SMS", "message": "SMS message"},
        headers=headers,
    )
    assert wa_sms.status_code == 422

    # SMS endpoint rejects WHATSAPP -> 422
    sms_wa = client.post(
        "/api/v1/customers/notifications/sms",
        json={"customer_id": cust["id"], "communication_type": "WHATSAPP", "message": "WhatsApp message"},
        headers=headers,
    )
    assert sms_wa.status_code == 422

    # Missing / empty message rejected
    assert client.post(
        "/api/v1/customers/notifications/sms",
        json={"customer_id": cust["id"], "communication_type": "SMS", "message": ""},
        headers=headers,
    ).status_code == 422


def test_campaign_send_no_500(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    cust1 = create_test_customer(headers_a, name="Camp Cust One")
    cust2 = create_test_customer(headers_a, name="Camp Cust Two")

    # Valid campaign send with lowercase communication_type (Must not 500!)
    camp_resp = client.post(
        "/api/v1/customers/campaigns/send",
        json={
            "customer_ids": [cust1["id"], cust2["id"]],
            "communication_type": "sms",
            "message": "Diwali Special Offer: 20% off on all items!",
        },
        headers=headers_a,
    )
    assert camp_resp.status_code == 200, camp_resp.text
    assert camp_resp.json()["total_customers"] == 2

    # Empty customer_ids rejected
    assert client.post(
        "/api/v1/customers/campaigns/send",
        json={"customer_ids": [], "communication_type": "sms", "message": "Offer message"},
        headers=headers_a,
    ).status_code == 422

    # Non-positive customer ID rejected
    assert client.post(
        "/api/v1/customers/campaigns/send",
        json={"customer_ids": [-1], "communication_type": "sms", "message": "Offer message"},
        headers=headers_a,
    ).status_code == 422

    # Invalid communication_type rejected
    assert client.post(
        "/api/v1/customers/campaigns/send",
        json={"customer_ids": [cust1["id"]], "communication_type": "telepathy", "message": "Offer message"},
        headers=headers_a,
    ).status_code == 422

    # Customer belonging to another tenant rejected with 404
    assert client.post(
        "/api/v1/customers/campaigns/send",
        json={"customer_ids": [cust1["id"]], "communication_type": "sms", "message": "Offer message"},
        headers=headers_b,
    ).status_code == 404

    # Non-existent customer rejected with 404
    assert client.post(
        "/api/v1/customers/campaigns/send",
        json={"customer_ids": [999999], "communication_type": "sms", "message": "Offer message"},
        headers=headers_a,
    ).status_code == 404


def test_customer_create_valid_names_and_invalid_names(tenant_a):
    headers, _ = tenant_a
    base_payload = {
        "phone": random_phone(),
        "address": "123 Main St, Pune",
        "birthday": "1990-05-15",
        "credit_limit": 0.00,
    }

    # Valid natural names with letters, spaces, hyphens, apostrophes, periods
    for valid_name in ["Rohan Desai", "O'Connor", "Mary-Jane", "Dr. Amit Patil"]:
        resp = client.post(
            "/api/v1/customers",
            json={**base_payload, "name": valid_name, "phone": random_phone()},
            headers=headers,
        )
        assert resp.status_code == 201, f"Failed for valid name: {valid_name}"
        assert resp.json()["name"] == valid_name

    # Invalid names rejected
    for invalid_name in ["123456", "@@@@@", "---@#$", "!@#$%", "A", "   "]:
        resp = client.post(
            "/api/v1/customers",
            json={**base_payload, "name": invalid_name, "phone": random_phone()},
            headers=headers,
        )
        assert resp.status_code == 422, f"Failed to reject invalid name: {invalid_name}"


def test_customer_list_name_filter_matching_and_unmatched_404(tenant_a):
    headers, _ = tenant_a

    # Create a distinct customer
    cust = create_test_customer(headers, name="Unique Name Alpha")

    # Match found -> 200 with matching customer
    resp_match = client.get("/api/v1/customers", params={"name": "Unique Name Alpha"}, headers=headers)
    assert resp_match.status_code == 200
    results = resp_match.json()
    assert len(results) >= 1
    assert any(c["id"] == cust["id"] for c in results)

    # Specific name filter with no match -> HTTP 404 (not bare 200 [])
    resp_unmatched = client.get("/api/v1/customers", params={"name": "swefghyy"}, headers=headers)
    assert resp_unmatched.status_code == 404, resp_unmatched.text
    assert "swefghyy" in resp_unmatched.json()["detail"]

    # Specific search filter with no match -> HTTP 404
    resp_unmatched_search = client.get("/api/v1/customers", params={"search": "nonexistenttermxyz"}, headers=headers)
    assert resp_unmatched_search.status_code == 404, resp_unmatched_search.text

    # Empty / whitespace name filter -> HTTP 422
    assert client.get("/api/v1/customers", params={"name": "   "}, headers=headers).status_code == 422
    assert client.get("/api/v1/customers", params={"search": "   "}, headers=headers).status_code == 422


def test_customer_subresource_structured_empty_responses(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    # Fresh customer in tenant A with zero sub-resources
    cust = create_test_customer(headers_a, name="Fresh Subresource Cust")
    cid = cust["id"]

    # 1. Orders: customer exists but 0 orders -> structured no-data response
    orders_resp = client.get(f"/api/v1/customers/{cid}/orders", headers=headers_a)
    assert orders_resp.status_code == 200, orders_resp.text
    odata = orders_resp.json()
    assert odata["success"] is True
    assert "No orders found" in odata["message"]
    assert odata["data"] == []

    # 2. Wallet transactions: customer exists but 0 transactions -> structured no-data response
    wt_resp = client.get(f"/api/v1/customers/wallet/transactions/{cid}", headers=headers_a)
    assert wt_resp.status_code == 200, wt_resp.text
    wt_data = wt_resp.json()
    assert wt_data["success"] is True
    assert "No wallet transactions found" in wt_data["message"]
    assert wt_data["data"] == []

    # 4. Notes: customer exists but 0 notes -> structured no-data response
    notes_path_resp = client.get(f"/api/v1/customers/notes/{cid}", headers=headers_a)
    assert notes_path_resp.status_code == 200, notes_path_resp.text
    ndata = notes_path_resp.json()
    assert ndata["success"] is True
    assert "No notes found" in ndata["message"]
    assert ndata["data"] == []

    notes_query_resp = client.get("/api/v1/customers/notes", params={"customer_id": cid}, headers=headers_a)
    assert notes_query_resp.status_code == 200
    assert notes_query_resp.json()["data"] == []

    # 5. Loyalty history: customer exists but 0 history -> structured no-data response
    lh_resp = client.get(f"/api/v1/customers/{cid}/loyalty/history", headers=headers_a)
    assert lh_resp.status_code == 200, lh_resp.text
    lh_data = lh_resp.json()
    assert lh_data["success"] is True
    assert "No loyalty history found" in lh_data["message"]
    assert lh_data["data"] == []

    # Cross-tenant and non-existing checks for all sub-resources -> 404
    for endpoint in [
        f"/api/v1/customers/{cid}/orders",
        f"/api/v1/customers/wallet/transactions/{cid}",
        f"/api/v1/customers/notes/{cid}",
        f"/api/v1/customers/{cid}/loyalty/history",
    ]:
        # Cross-tenant access
        assert client.get(endpoint, headers=headers_b).status_code == 404, f"Cross-tenant leak on {endpoint}"

    for endpoint in [
        "/api/v1/customers/999999/orders",
        "/api/v1/customers/wallet/transactions/999999",
        "/api/v1/customers/notes/999999",
        "/api/v1/customers/999999/loyalty/history",
    ]:
        # Non-existing access
        assert client.get(endpoint, headers=headers_a).status_code == 404, f"Failed 404 on {endpoint}"


def test_wallet_remarks_and_reference_validation(tenant_a):
    headers, _ = tenant_a
    cust = create_test_customer(headers, name="Wallet Remarks Cust")

    valid_ref = str(random.randint(10000000, 99999999))

    # Reject alphabetic-only, placeholder, empty, whitespace, and special-char reference numbers
    for bad_ref in ["ABC", "RANDOM", "TEST", "HELLO", "string", "abc", "CR#1", "!@#$%", "   ", ""]:
        res = client.post(
            "/api/v1/customers/wallet/credit",
            json={"customer_id": cust["id"], "amount": 100.0, "reference_no": bad_ref, "remarks": "Top-up balance"},
            headers=headers,
        )
        assert res.status_code == 422, f"Failed to reject bad reference_no: {bad_ref}"

    # Accept valid alphanumeric reference numbers (e.g. REF12345, 12345678)
    for good_ref in ["REF12345", "ABC123", "123ABC", valid_ref]:
        ref_unique = f"{good_ref}_{random.randint(100, 999)}"
        res = client.post(
            "/api/v1/customers/wallet/credit",
            json={"customer_id": cust["id"], "amount": 10.0, "reference_no": ref_unique, "remarks": "Top-up balance"},
            headers=headers,
        )
        assert res.status_code == 200, f"Failed to accept valid reference_no: {ref_unique}"

    # Reject invalid remarks (numeric-only, symbol-only, placeholder "string", empty, whitespace)
    for bad_remark in ["12345678", "@@@@@", "-------", "!@#$%", "string", "", "   "]:
        ref_temp = str(random.randint(10000000, 99999999))
        res = client.post(
            "/api/v1/customers/wallet/credit",
            json={"customer_id": cust["id"], "amount": 100.0, "reference_no": ref_temp, "remarks": bad_remark},
            headers=headers,
        )
        assert res.status_code == 422, f"Failed to reject bad remarks: {bad_remark}"

    # Remarks is optional per P1 schema: None is accepted
    res_none = client.post(
        "/api/v1/customers/wallet/credit",
        json={"customer_id": cust["id"], "amount": 100.0, "reference_no": str(random.randint(10000000, 99999999)), "remarks": None},
        headers=headers,
    )
    assert res_none.status_code == 200

    # In debit: invalid remarks must fail with 422 BEFORE balance check (even if balance is 0)
    res_debit_bad_remark = client.post(
        "/api/v1/customers/wallet/debit",
        json={"customer_id": cust["id"], "amount": 50000.0, "reference_no": f"REF{random.randint(10000, 99999)}", "remarks": "12345678"},
        headers=headers,
    )
    assert res_debit_bad_remark.status_code == 422, "Invalid remarks should fail with 422 before insufficient balance"

    # Natural-language remarks with legitimate letters/punctuation (no digits) must be accepted
    good_remarks = [
        "Wallet credit",
        "Customer payment",
        "Refund adjustment",
        "Customer wallet top-up",
        "Cash payment received",
        "Refund adjustment for returned order",
        "Manual wallet credit - approved by manager.",
    ]
    for remark in good_remarks:
        ref_good = str(random.randint(10000000, 99999999))
        res_good = client.post(
            "/api/v1/customers/wallet/credit",
            json={"customer_id": cust["id"], "amount": 10.0, "reference_no": ref_good, "remarks": remark},
            headers=headers,
        )
        assert res_good.status_code == 200, f"Failed to accept valid remark: {remark}"
        assert res_good.json()["remarks"] == remark

    # 1. Reject excessively long reference numbers (> 30 characters, e.g. 71-digit from Image 1)
    long_ref_71 = "12345551414502450421155312556431256431205431205128946513264451326451324865132"
    res_long_ref = client.post(
        "/api/v1/customers/wallet/credit",
        json={"customer_id": cust["id"], "amount": 1.0, "reference_no": long_ref_71, "remarks": "Wallet recharge"},
        headers=headers,
    )
    assert res_long_ref.status_code == 422, "Excessively long reference number must be rejected"

    # Reject reference number < 3 characters (e.g. '12')
    res_short_ref = client.post(
        "/api/v1/customers/wallet/credit",
        json={"customer_id": cust["id"], "amount": 1.0, "reference_no": "12", "remarks": "Wallet recharge"},
        headers=headers,
    )
    assert res_short_ref.status_code == 422, "Reference number < 3 characters must be rejected"

    # 2. Reject remarks containing numbers (digits strictly forbidden per user requirement)
    for num_remark in ["Order 123", "Cash 500", "Refund 1", "Bill no 456"]:
        res_num_remark = client.post(
            "/api/v1/customers/wallet/credit",
            json={"customer_id": cust["id"], "amount": 1.0, "reference_no": str(random.randint(10000000, 99999999)), "remarks": num_remark},
            headers=headers,
        )
        assert res_num_remark.status_code == 422, f"Remarks containing numbers must fail with 422: {num_remark}"

    # 3. Reject placeholder remarks 'NA' (from Image 1)
    res_na = client.post(
        "/api/v1/customers/wallet/credit",
        json={"customer_id": cust["id"], "amount": 1.0, "reference_no": str(random.randint(10000000, 99999999)), "remarks": "NA"},
        headers=headers,
    )
    assert res_na.status_code == 422, "Remarks placeholder 'NA' must be rejected"

    # 4. Reject excessively long remarks (> 100 characters) and keyboard smash gibberish (from Image 2)
    gibberish_smash = "fvygbhjnhgvftdszerxdtcfygubhugytfdrxtcfygvubhvgctdxrtcfyguhjnhbugvyftdrseaeszrdxtcfvgybhunjimjnihubgyvftcdrxsezxdrctfvgybhunjhgyftdxrctfvgbhuugyftdctfvgybhuuuuujinnnnnhugyfdxrfgybhu ybhu"
    res_smash = client.post(
        "/api/v1/customers/wallet/credit",
        json={"customer_id": cust["id"], "amount": 1.0, "reference_no": "123", "remarks": gibberish_smash},
        headers=headers,
    )
    assert res_smash.status_code == 422, "Excessively long/gibberish remarks must be rejected"

    # 5. Verify the EXACT same validations apply to DEBIT wallet (/api/v1/customers/wallet/debit)
    res_debit_long_ref = client.post(
        "/api/v1/customers/wallet/debit",
        json={"customer_id": cust["id"], "amount": 1.0, "reference_no": long_ref_71, "remarks": "Wallet debit"},
        headers=headers,
    )
    assert res_debit_long_ref.status_code == 422, "Debit must reject long reference number"

    res_debit_num_remark = client.post(
        "/api/v1/customers/wallet/debit",
        json={"customer_id": cust["id"], "amount": 1.0, "reference_no": f"REF{random.randint(10000, 99999)}", "remarks": "Debit 123"},
        headers=headers,
    )
    assert res_debit_num_remark.status_code == 422, "Debit must reject remarks with numbers"

    res_debit_na = client.post(
        "/api/v1/customers/wallet/debit",
        json={"customer_id": cust["id"], "amount": 1.0, "reference_no": f"REF{random.randint(10000, 99999)}", "remarks": "NA"},
        headers=headers,
    )
    assert res_debit_na.status_code == 422, "Debit must reject NA placeholder remarks"

    res_debit_smash = client.post(
        "/api/v1/customers/wallet/debit",
        json={"customer_id": cust["id"], "amount": 1.0, "reference_no": f"REF{random.randint(10000, 99999)}", "remarks": gibberish_smash},
        headers=headers,
    )
    assert res_debit_smash.status_code == 422, "Debit must reject excessively long/gibberish remarks"


def test_loyalty_earn_reason_validation(tenant_a):
    headers, _ = tenant_a
    cust = create_test_customer(headers, name="Loyalty Reason Cust")

    # Reject invalid reason (numeric, symbols, "string", empty, whitespace, missing, null)
    for bad_reason in ["12345", "@@@@", "-------", "string", "", "   ", None]:
        res = client.post(
            "/api/v1/customers/loyalty/earn",
            json={"customer_id": cust["id"], "points": 100, "reason": bad_reason},
            headers=headers,
        )
        assert res.status_code == 422, f"Failed to reject bad reason: {bad_reason}"

    # Missing reason rejected
    res_missing = client.post(
        "/api/v1/customers/loyalty/earn",
        json={"customer_id": cust["id"], "points": 100},
        headers=headers,
    )
    assert res_missing.status_code == 422

    # Accept valid natural reasons
    for good_reason in ["Purchase reward", "Bonus points for customer purchase", "Promotional loyalty reward"]:
        res_good = client.post(
            "/api/v1/customers/loyalty/earn",
            json={"customer_id": cust["id"], "points": 50, "reason": good_reason},
            headers=headers,
        )
        assert res_good.status_code == 200, f"Failed for good reason: {good_reason}"
        assert res_good.json()["reason"] == good_reason

    # Redeem loyalty: reject empty, whitespace (" "), numeric-only, symbols, placeholder reasons, and string IDs/points
    for bad_reason in ["", " ", "   ", "12345", "@@@@", "-------", "string", "aaaa", "<script>alert(1)</script>"]:
        res_bad_redeem = client.post(
            "/api/v1/customers/loyalty/redeem",
            json={"customer_id": cust["id"], "points": 1, "reason": bad_reason},
            headers=headers,
        )
        assert res_bad_redeem.status_code == 422, f"Redeem must reject bad reason={bad_reason!r}, got {res_bad_redeem.status_code}"

    assert client.post(
        "/api/v1/customers/loyalty/redeem",
        json={"customer_id": str(cust["id"]), "points": 1, "reason": "Discount redemption"},
        headers=headers,
    ).status_code == 422

    assert client.post(
        "/api/v1/customers/loyalty/redeem",
        json={"customer_id": cust["id"], "points": "1", "reason": "Discount redemption"},
        headers=headers,
    ).status_code == 422

    # Valid redeem reason succeeds
    res_good_redeem = client.post(
        "/api/v1/customers/loyalty/redeem",
        json={"customer_id": cust["id"], "points": 10, "reason": "  Discount on invoice purchase  "},
        headers=headers,
    )
    assert res_good_redeem.status_code == 200, res_good_redeem.text
    assert res_good_redeem.json()["reason"] == "Discount on invoice purchase"


def test_loyalty_four_apis_stats_list_update_delete_and_validation(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    # 1. Setup customers for tenant A and tenant B
    cust1 = create_test_customer(headers_a, name="Loyalty Member One")
    cust2 = create_test_customer(headers_a, name="Loyalty Member Two")
    cust_b = create_test_customer(headers_b, name="Tenant B Loyalty Member")

    # Give cust1 some initial points via earn
    earn_resp = client.post(
        "/api/v1/customers/loyalty/earn",
        json={"customer_id": cust1["id"], "points": 1200, "reason": "Initial store shopping reward"},
        headers=headers_a,
    )
    assert earn_resp.status_code == 200

    # =========================================================================
    # API 1: STATS API (GET /api/v1/customers/loyalty/stats)
    # =========================================================================
    stats_resp_a = client.get("/api/v1/customers/loyalty/stats", headers=headers_a)
    assert stats_resp_a.status_code == 200
    sdata_a = stats_resp_a.json()["data"]
    assert sdata_a["active_members"] >= 1
    assert sdata_a["points_in_circulation"] >= 1200
    assert float(sdata_a["points_liability_amount"]) >= 120.00
    assert "points_redeemed_this_month" in sdata_a
    assert "amount_saved_this_month" in sdata_a
    assert "avg_spend_per_member_bill" in sdata_a

    # Tenant isolation for stats
    stats_resp_b = client.get("/api/v1/customers/loyalty/stats", headers=headers_b)
    assert stats_resp_b.status_code == 200
    assert stats_resp_b.json()["data"]["points_in_circulation"] == 0

    # =========================================================================
    # API 2: LIST API (GET /api/v1/customers/loyalty)
    # =========================================================================
    list_resp = client.get("/api/v1/customers/loyalty", headers=headers_a)
    assert list_resp.status_code == 200
    ldata = list_resp.json()
    assert ldata["success"] is True
    assert ldata["total"] >= 2
    assert any(c["customer_id"] == cust1["id"] for c in ldata["data"])
    # Cust_b must not appear in tenant A's list
    assert not any(c["customer_id"] == cust_b["id"] for c in ldata["data"])

    # Search filter works
    search_resp = client.get("/api/v1/customers/loyalty", params={"search": "Member One"}, headers=headers_a)
    assert search_resp.status_code == 200
    assert any(c["customer_id"] == cust1["id"] for c in search_resp.json()["data"])

    # Rejects invalid query parameters (script, forbidden symbol spam, bad pagination)
    assert client.get("/api/v1/customers/loyalty", params={"page": 0}, headers=headers_a).status_code == 422
    assert client.get("/api/v1/customers/loyalty", params={"page_size": 0}, headers=headers_a).status_code == 422
    assert client.get("/api/v1/customers/loyalty", params={"page_size": 200}, headers=headers_a).status_code == 422
    assert client.get("/api/v1/customers/loyalty", params={"search": "<script>alert(1)</script>"}, headers=headers_a).status_code == 422
    assert client.get("/api/v1/customers/loyalty", params={"search": "[[[]]]"}, headers=headers_a).status_code == 422

    # =========================================================================
    # API 3: UPDATE API (PUT /api/v1/customers/{customer_id}/loyalty)
    # =========================================================================
    # Valid update
    update_valid_resp = client.put(
        f"/api/v1/customers/{cust1['id']}/loyalty",
        json={"points": 500, "reason": "Customer compensation for delayed delivery"},
        headers=headers_a,
    )
    assert update_valid_resp.status_code == 200
    assert update_valid_resp.json()["balance_points"] == 500

    # Cross-tenant update rejected with 404
    assert client.put(
        f"/api/v1/customers/{cust1['id']}/loyalty",
        json={"points": 200, "reason": "Cross tenant attempt reward"},
        headers=headers_b,
    ).status_code == 404

    # Non-existent customer rejected with 404
    assert client.put(
        "/api/v1/customers/99999999/loyalty",
        json={"points": 200, "reason": "Non existent customer points"},
        headers=headers_a,
    ).status_code == 404

    # Strict validation: Rejects negative points and non-integer points
    assert client.put(
        f"/api/v1/customers/{cust1['id']}/loyalty",
        json={"points": -10, "reason": "Valid reason for negative points"},
        headers=headers_a,
    ).status_code == 422

    assert client.put(
        f"/api/v1/customers/{cust1['id']}/loyalty",
        json={"points": "invalid_points", "reason": "Valid reason for string points"},
        headers=headers_a,
    ).status_code == 422

    # Strict validation: Rejects all random/meaningless data in reason field
    # (empty, null, "string", 12233, @@#$%, ppppp, -----, [[[]]], >?"{P:><L:"{:., HTDFFGHGKGKHK)
    invalid_reasons = [
        "",
        "   ",
        None,
        "string",
        "null",
        "none",
        "undefined",
        "test",
        "dummy",
        "sample",
        "placeholder",
        "12233",
        "123456",
        "@@#$%",
        "!@#$%",
        "ppppp",
        "aaaaa",
        "-----",
        "+++++",
        "/////",
        "[[[]]]",
        "{{}}",
        "|||||",
        ">?\"{P:><L:\"{:.",
        "HTDFFGHGKGKHK",
        "qwrtyp",
    ]
    for bad_reason in invalid_reasons:
        bad_resp = client.put(
            f"/api/v1/customers/{cust1['id']}/loyalty",
            json={"points": 100, "reason": bad_reason},
            headers=headers_a,
        )
        assert bad_resp.status_code == 422, f"Failed to reject invalid reason '{bad_reason}': status {bad_resp.status_code}"

    # Missing reason rejected with 422
    assert client.put(
        f"/api/v1/customers/{cust1['id']}/loyalty",
        json={"points": 100},
        headers=headers_a,
    ).status_code == 422

    # =========================================================================
    # API 4: DELETE API (DELETE /api/v1/customers/{customer_id}/loyalty)
    # =========================================================================
    # Cross-tenant delete rejected with 404
    assert client.delete(f"/api/v1/customers/{cust1['id']}/loyalty", headers=headers_b).status_code == 404

    # Non-existent customer delete rejected with 404
    assert client.delete("/api/v1/customers/99999999/loyalty", headers=headers_a).status_code == 404

    # Valid delete resets points to 0
    del_resp = client.delete(f"/api/v1/customers/{cust1['id']}/loyalty", headers=headers_a)
    assert del_resp.status_code == 200
    del_data = del_resp.json()
    assert del_data["success"] is True
    assert del_data["data"]["customer_id"] == cust1["id"]
    assert del_data["data"]["loyalty_points"] == 0

    # Verify customer points is now 0 via GET customer
    cust_check = client.get(f"/api/v1/customers/{cust1['id']}", headers=headers_a)
    assert cust_check.status_code == 200
    assert cust_check.json()["loyalty_points"] == 0


def test_list_customers_status_pagination_and_legacy_serialization(tenant_a, tenant_b):
    headers_a, user_a = tenant_a
    headers_b, user_b = tenant_b

    # Create several customers for tenant A
    cust1 = create_test_customer(headers_a, name="Alpha Customer One")
    cust2 = create_test_customer(headers_a, name="Beta Customer Two")
    cust3 = create_test_customer(headers_a, name="Gamma Customer Three")

    # Create a customer for tenant B
    cust_b = create_test_customer(headers_b, name="Tenant B Only Cust")

    # 1. status works independently (active, inactive, blocked) without name/mobile/segment
    res_active = client.get("/api/v1/customers", params={"status": "active"}, headers=headers_a)
    assert res_active.status_code == 200
    active_ids = [c["id"] for c in res_active.json()]
    assert cust1["id"] in active_ids
    assert cust2["id"] in active_ids
    assert cust_b["id"] not in active_ids

    res_inactive = client.get("/api/v1/customers", params={"status": "inactive"}, headers=headers_a)
    assert res_inactive.status_code == 200
    assert isinstance(res_inactive.json(), list)

    res_blocked = client.get("/api/v1/customers", params={"status": "blocked"}, headers=headers_a)
    assert res_blocked.status_code == 200
    assert res_blocked.json() == []  # Empty result returns [] (200 OK), not 404 or 500

    # 2. page works independently
    res_p1 = client.get("/api/v1/customers", params={"page": 1}, headers=headers_a)
    assert res_p1.status_code == 200
    assert len(res_p1.json()) >= 3

    res_p2 = client.get("/api/v1/customers", params={"page": 2}, headers=headers_a)
    assert res_p2.status_code == 200
    assert isinstance(res_p2.json(), list)

    # 3. page_size works independently
    res_ps1 = client.get("/api/v1/customers", params={"page_size": 1}, headers=headers_a)
    assert res_ps1.status_code == 200
    assert len(res_ps1.json()) == 1

    res_ps10 = client.get("/api/v1/customers", params={"page_size": 10}, headers=headers_a)
    assert res_ps10.status_code == 200
    assert len(res_ps10.json()) >= 3

    res_ps100 = client.get("/api/v1/customers", params={"page_size": 100}, headers=headers_a)
    assert res_ps100.status_code == 200

    # 4. Combinations work
    res_comb1 = client.get("/api/v1/customers", params={"page": 1, "page_size": 2}, headers=headers_a)
    assert res_comb1.status_code == 200
    assert len(res_comb1.json()) == 2

    res_comb2 = client.get("/api/v1/customers", params={"status": "active", "page": 1, "page_size": 10}, headers=headers_a)
    assert res_comb2.status_code == 200
    assert len(res_comb2.json()) >= 3

    # 5. Invalid parameters return HTTP 422, NEVER 500
    for bad_status in ["test", "invalid_status", "ACTIVE", "", "   "]:
        res_bad_s = client.get("/api/v1/customers", params={"status": bad_status}, headers=headers_a)
        assert res_bad_s.status_code == 422, f"Expected 422 for status={bad_status}, got {res_bad_s.status_code}"

    for bad_page in [0, -1, "abc", ""]:
        res_bad_p = client.get("/api/v1/customers", params={"page": bad_page}, headers=headers_a)
        assert res_bad_p.status_code == 422, f"Expected 422 for page={bad_page}, got {res_bad_p.status_code}"

    for bad_ps in [0, -1, 101, 150, "abc", ""]:
        res_bad_ps = client.get("/api/v1/customers", params={"page_size": bad_ps}, headers=headers_a)
        assert res_bad_ps.status_code == 422, f"Expected 422 for page_size={bad_ps}, got {res_bad_ps.status_code}"

    # 6. Legacy database record resilience (simulate record with empty segment="")
    from app.core.database import SessionLocal
    from app.models.customer import Customer
    db = SessionLocal()
    try:
        legacy_cust = Customer(
            tenant_id=user_a["tenant_id"],
            name="Legacy Customer Empty Seg",
            phone=random_phone(),
            address="Legacy Address",
            status="active",
            segment="",  # Empty string in database (causes 500 without our fix)
            loyalty_points=0,
            total_spend=0,
        )
        db.add(legacy_cust)
        db.commit()
        db.refresh(legacy_cust)

        # GET with status=active must succeed with 200 (not 500)
        res_legacy_status = client.get("/api/v1/customers", params={"status": "active"}, headers=headers_a)
        assert res_legacy_status.status_code == 200, f"Failed on legacy record with status=active: {res_legacy_status.text}"
        data = res_legacy_status.json()
        leg_entry = next((c for c in data if c["id"] == legacy_cust.id), None)
        assert leg_entry is not None
        assert leg_entry["segment"] in ("new", "regular", "vip", "inactive")

        # GET with page=1 must succeed with 200 (not 500)
        res_legacy_page = client.get("/api/v1/customers", params={"page": 1, "page_size": 10}, headers=headers_a)
        assert res_legacy_page.status_code == 200

        # Legacy database record with empty status=""
        legacy_cust2 = Customer(
            tenant_id=user_a["tenant_id"],
            name="Legacy Customer Empty Status",
            phone=random_phone(),
            address="Legacy Address 2",
            status="",  # Empty string in database
            segment="regular",
            loyalty_points=0,
            total_spend=0,
        )
        db.add(legacy_cust2)
        db.commit()
        db.refresh(legacy_cust2)

        res_legacy_status2 = client.get("/api/v1/customers", headers=headers_a)
        assert res_legacy_status2.status_code == 200
        data2 = res_legacy_status2.json()
        leg_entry2 = next((c for c in data2 if c["id"] == legacy_cust2.id), None)
        assert leg_entry2 is not None
        assert leg_entry2["status"] in ("active", "inactive", "blocked")

        # 7. Mobile filtering
        res_mobile = client.get("/api/v1/customers", params={"mobile": cust1["phone"]}, headers=headers_a)
        assert res_mobile.status_code == 200
        assert any(c["id"] == cust1["id"] for c in res_mobile.json())

        # 8. Segment filtering
        res_seg_new = client.get("/api/v1/customers", params={"segment": "new"}, headers=headers_a)
        assert res_seg_new.status_code == 200
        assert isinstance(res_seg_new.json(), list)

        res_seg_reg = client.get("/api/v1/customers", params={"segment": "regular"}, headers=headers_a)
        assert res_seg_reg.status_code == 200
        assert isinstance(res_seg_reg.json(), list)

        # 9. No matching records on filters (status/segment) returns 200 with [] (never 404/500)
        res_seg_empty = client.get("/api/v1/customers", params={"segment": "inactive"}, headers=headers_a)
        assert res_seg_empty.status_code == 200
        assert res_seg_empty.json() == []

    finally:
        db.close()


# ============================================================================
# P2 TASK 11 — CUSTOMER MULTI-TENANT ISOLATION TESTS
# ============================================================================

def test_cross_tenant_same_phone_allowed(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b
    shared_phone = random_phone()

    # Tenant A creates customer with shared_phone
    res_a = client.post(
        "/api/v1/customers",
        json={"name": "Tenant A Cust", "phone": shared_phone, "address": "123 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_a.status_code == 201, res_a.text
    assert res_a.json()["phone"] == shared_phone

    # Tenant B creates customer with same shared_phone -> must succeed
    res_b = client.post(
        "/api/v1/customers",
        json={"name": "Tenant B Cust", "phone": shared_phone, "address": "456 Avenue, Mumbai", "credit_limit": 0.00},
        headers=headers_b,
    )
    assert res_b.status_code == 201, res_b.text
    assert res_b.json()["phone"] == shared_phone


def test_cross_tenant_same_email_allowed(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b
    shared_email = f"shared_{uuid.uuid4().hex[:8]}@example.com"

    # Tenant A creates customer with shared_email
    res_a = client.post(
        "/api/v1/customers",
        json={
            "name": "Tenant A Cust",
            "phone": random_phone(),
            "email": shared_email,
            "address": "123 Street, Pune",
            "credit_limit": 0.00,
        },
        headers=headers_a,
    )
    assert res_a.status_code == 201, res_a.text
    assert res_a.json()["email"] == shared_email

    # Tenant B creates customer with same shared_email -> must succeed
    res_b = client.post(
        "/api/v1/customers",
        json={
            "name": "Tenant B Cust",
            "phone": random_phone(),
            "email": shared_email,
            "address": "456 Avenue, Mumbai",
            "credit_limit": 0.00,
        },
        headers=headers_b,
    )
    assert res_b.status_code == 201, res_b.text
    assert res_b.json()["email"] == shared_email


def test_same_tenant_duplicate_phone_rejected(tenant_a):
    headers_a, _ = tenant_a
    phone = random_phone()

    res_1 = client.post(
        "/api/v1/customers",
        json={"name": "Customer One", "phone": phone, "address": "123 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_1.status_code == 201, res_1.text

    # Second creation with identical phone in same tenant must return 409 Conflict
    res_2 = client.post(
        "/api/v1/customers",
        json={"name": "Customer Two", "phone": phone, "address": "789 Road, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_2.status_code == 409
    assert "phone" in str(res_2.json()).lower()


def test_same_tenant_duplicate_email_rejected(tenant_a):
    headers_a, _ = tenant_a
    email = f"dup_{uuid.uuid4().hex[:8]}@example.com"

    res_1 = client.post(
        "/api/v1/customers",
        json={"name": "Customer One", "phone": random_phone(), "email": email, "address": "123 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_1.status_code == 201, res_1.text

    # Second creation with identical email in same tenant must return 409 Conflict
    res_2 = client.post(
        "/api/v1/customers",
        json={"name": "Customer Two", "phone": random_phone(), "email": email, "address": "789 Road, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_2.status_code == 409
    assert "email" in str(res_2.json()).lower()


def test_same_tenant_multiple_null_emails_allowed(tenant_a):
    headers_a, _ = tenant_a

    res_1 = client.post(
        "/api/v1/customers",
        json={"name": "Customer No Email One", "phone": random_phone(), "email": None, "address": "123 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_1.status_code == 201, res_1.text
    assert res_1.json()["email"] is None

    res_2 = client.post(
        "/api/v1/customers",
        json={"name": "Customer No Email Two", "phone": random_phone(), "email": None, "address": "456 Avenue, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_2.status_code == 201, res_2.text
    assert res_2.json()["email"] is None


def test_cross_tenant_update_same_phone_and_email_allowed(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b
    shared_phone = random_phone()
    shared_email = f"update_{uuid.uuid4().hex[:8]}@example.com"

    # Tenant A creates customer with shared_phone and shared_email
    res_a = client.post(
        "/api/v1/customers",
        json={"name": "Customer Alpha", "phone": shared_phone, "email": shared_email, "address": "123 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_a.status_code == 201, res_a.text

    # Tenant B creates customer with distinct phone and email
    res_b = client.post(
        "/api/v1/customers",
        json={"name": "Customer Beta", "phone": random_phone(), "email": f"b_{uuid.uuid4().hex[:8]}@example.com", "address": "456 Avenue, Pune", "credit_limit": 0.00},
        headers=headers_b,
    )
    assert res_b.status_code == 201, res_b.text
    cust_b_id = res_b.json()["id"]

    # Tenant B updates customer B to use Tenant A's shared_phone and shared_email -> must succeed
    res_update = client.put(
        f"/api/v1/customers/{cust_b_id}",
        json={"phone": shared_phone, "email": shared_email},
        headers=headers_b,
    )
    assert res_update.status_code == 200, res_update.text
    assert res_update.json()["phone"] == shared_phone
    assert res_update.json()["email"] == shared_email


def test_cross_tenant_access_blocked_comprehensive(tenant_a, tenant_b):
    headers_a, _ = tenant_a
    headers_b, _ = tenant_b

    # Tenant A creates customer
    res_a = client.post(
        "/api/v1/customers",
        json={"name": "Customer Alpha", "phone": random_phone(), "address": "123 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_a.status_code == 201
    cust_a_id = res_a.json()["id"]

    # Tenant B GET customer A -> 404
    get_res = client.get(f"/api/v1/customers/{cust_a_id}", headers=headers_b)
    assert get_res.status_code == 404

    # Tenant B UPDATE customer A -> 404
    put_res = client.put(f"/api/v1/customers/{cust_a_id}", json={"name": "Hacked Name"}, headers=headers_b)
    assert put_res.status_code == 404

    # Tenant B wallet credit customer A -> 404
    credit_res = client.post(
        f"/api/v1/customers/{cust_a_id}/wallet/credit",
        json={"amount": 100.0, "reference_no": f"ref_{uuid.uuid4().hex[:6]}"},
        headers=headers_b,
    )
    assert credit_res.status_code == 404

    # Tenant B wallet debit customer A -> 404
    debit_res = client.post(
        f"/api/v1/customers/{cust_a_id}/wallet/debit",
        json={"amount": 50.0, "reference_no": f"ref_{uuid.uuid4().hex[:6]}"},
        headers=headers_b,
    )
    assert debit_res.status_code == 404

    # Tenant B wallet transactions customer A -> 404
    tx_res = client.get(f"/api/v1/customers/{cust_a_id}/wallet/transactions", headers=headers_b)
    assert tx_res.status_code == 404


def test_customer_email_case_and_whitespace_normalization(tenant_a):
    headers_a, _ = tenant_a
    raw_email = "  user.shopper@example.com  "
    normalized_email = "user.shopper@example.com"

    res_1 = client.post(
        "/api/v1/customers",
        json={"name": "Customer Normalization", "phone": random_phone(), "email": raw_email, "address": "123 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_1.status_code == 201, res_1.text
    assert res_1.json()["email"] == normalized_email

    # Email starting with or containing uppercase letters must fail with 422
    res_upper = client.post(
        "/api/v1/customers",
        json={"name": "Customer Uppercase", "phone": random_phone(), "email": "User.Shopper@Example.COM", "address": "123 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_upper.status_code == 422
    assert "lowercase" in res_upper.text.lower()

    # Attempting to register duplicate email in same tenant must fail with 409
    res_2 = client.post(
        "/api/v1/customers",
        json={"name": "Customer Collide", "phone": random_phone(), "email": normalized_email, "address": "456 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_2.status_code == 409


def test_customer_phone_representation_regression(tenant_a):
    headers_a, _ = tenant_a
    phone_10_digit = "9876500001"
    phone_plus91 = "+919876500002"

    res_1 = client.post(
        "/api/v1/customers",
        json={"name": "Customer Ten Digit", "phone": phone_10_digit, "address": "123 Street, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_1.status_code == 201, res_1.text
    assert res_1.json()["phone"] == phone_10_digit

    res_2 = client.post(
        "/api/v1/customers",
        json={"name": "Customer Plus Ninety", "phone": phone_plus91, "address": "456 Avenue, Pune", "credit_limit": 0.00},
        headers=headers_a,
    )
    assert res_2.status_code == 201, res_2.text
    assert res_2.json()["phone"] == phone_plus91


def test_create_customer_capital_email_rejected(tenant_a):
    headers_a, _ = tenant_a
    # Email starting with capital letter (e.g. Prasad.patil.alibag@gmail.com)
    res = client.post(
        "/api/v1/customers",
        json={
            "name": "Prasad Patil",
            "phone": random_phone(),
            "email": "Prasad.patil.alibag@gmail.com",
            "address": "Alibag, Raigad - 402201",
            "credit_limit": 0.00,
        },
        headers=headers_a,
    )
    assert res.status_code == 422
    assert "lowercase" in res.text.lower()


def test_create_customer_invalid_and_typo_email_rejected(tenant_a):
    headers_a, _ = tenant_a

    # Test the exact invalid email from user screenshot: chetanahire121@gmail.comm
    invalid_emails = [
        "chetanahire121@gmail.comm",    # .comm typo from user issue
        "chetanahire121@gmail.con",     # .con typo
        "chetanahire121@gmail.cmo",     # .cmo typo
        "chetanahire121@gmail.coom",    # .coom typo
        "chetanahire121@gmaill.com",    # domain spelling typo
        "chetanahire121@yahoo.comm",    # .comm on yahoo
        "chetanahire121@yahooo.com",    # yahooo typo
        "user@store.comm",              # custom store with .comm
        "user@store.inn",               # .inn typo
        "user@store.orgg",              # .orgg typo
        "user@store.nett",              # .nett typo
        "user..name@store.com",         # consecutive dots in username
        "user@store..com",              # consecutive dots in domain
        "user@store",                   # missing TLD extension
        "user@.com",                    # missing domain name
        "user@",                        # missing domain completely
        "@store.com",                   # missing username
        "string",                       # placeholder string
        "null",                         # placeholder null
        "che tan@gmail.com",            # gap in username characters
        "c h e t a n@gmail.com",        # multiple gaps in characters
        "chetan @gmail.com",            # space before @
        "chetan@ gmail.com",            # space after @
        "chetan@g mail.com",            # gap in domain characters
        "chetan@gmail. com",            # gap before TLD
        "chetan@gmail .com",            # gap before dot
    ]

    for inv_email in invalid_emails:
        res = client.post(
            "/api/v1/customers",
            json={
                "name": "Chetan Ahire",
                "phone": random_phone(),
                "email": inv_email,
                "address": "Kurandvad, Kolhapur, Maharashtra",
                "credit_limit": 5000.00,
            },
            headers=headers_a,
        )
        assert res.status_code == 422, f"Expected 422 for invalid email '{inv_email}', got {res.status_code}: {res.text}"

    # Verify that the correct valid email format is accepted
    valid_res = client.post(
        "/api/v1/customers",
        json={
            "name": "Chetan Ahire",
            "phone": random_phone(),
            "email": "chetanahire121@gmail.com",
            "address": "Kurandvad, Kolhapur, Maharashtra",
            "credit_limit": 5000.00,
        },
        headers=headers_a,
    )
    assert valid_res.status_code == 201, f"Expected 201 for valid email, got {valid_res.status_code}: {valid_res.text}"
    assert valid_res.json()["email"] == "chetanahire121@gmail.com"

    # Verify that email with leading/trailing space (from screenshot: " chetan@gmail.com")
    # is cleanly trimmed and saved without spaces in database
    res_leading_space = client.post(
        "/api/v1/customers",
        json={
            "name": "Chetan Hire",
            "phone": random_phone(),
            "email": " chetan@gmail.com",
            "address": "Kurandvad, Kolhapur, Maharashtra",
            "credit_limit": 5000.00,
        },
        headers=headers_a,
    )
    assert res_leading_space.status_code == 201
    assert res_leading_space.json()["email"] == "chetan@gmail.com"  # Cleanly trimmed, never " chetan@gmail.com"


def test_create_customer_serial_and_dummy_phone_rejected(tenant_a):
    headers_a, _ = tenant_a
    dummy_phones = [
        "+919876543210",  # Descending serial from screenshot
        "9876543210",     # 10-digit descending serial
        "6789012345",     # 10-digit ascending serial
        "9123456789",     # 9-digit ascending sequence
        "9999999999",     # All identical digits
        "8888888888",     # All identical digits
        "9000000000",     # Dummy trailing 9 zeros
        "8000000000",     # Dummy trailing 9 zeros
        "9876500000",     # Ending with 5 dummy zeros
        "9800000123",     # 5 consecutive identical digits
    ]

    for p in dummy_phones:
        res = client.post(
            "/api/v1/customers",
            json={
                "name": "Ramesh Patil",
                "phone": p,
                "email": "ramesh.patil@example.com",
                "address": "Pen City",
                "credit_limit": 0.00,
            },
            headers=headers_a,
        )
        assert res.status_code == 422, f"Expected 422 for dummy/serial phone '{p}', got {res.status_code}: {res.text}"


def test_create_and_update_customer_invalid_boolean_rejected(tenant_a):
    headers_a, _ = tenant_a

    invalid_bool_values = ["YES", "yes", "NO", "no", "true", "false", 1, 0, "Y", "N"]

    for val in invalid_bool_values:
        # 1. Reject on whatsapp_opt_in
        res = client.post(
            "/api/v1/customers",
            json={
                "name": "Vikas Kale",
                "phone": random_phone(),
                "email": f"vikas.{random.randint(1000, 9999)}@example.com",
                "address": "Pimpri, Pune - 411017",
                "whatsapp_opt_in": val,
                "credit_limit": 0.00,
            },
            headers=headers_a,
        )
        assert res.status_code == 422, f"Expected 422 for whatsapp_opt_in={val!r}, got {res.status_code}: {res.text}"
        assert "expected a boolean" in res.text.lower() or "boolean" in res.text.lower()

        # 2. Reject on sms_opt_in
        res_sms = client.post(
            "/api/v1/customers",
            json={
                "name": "Vikas Kale",
                "phone": random_phone(),
                "email": f"vikas.{random.randint(1000, 9999)}@example.com",
                "address": "Pimpri, Pune - 411017",
                "sms_opt_in": val,
                "credit_limit": 0.00,
            },
            headers=headers_a,
        )
        assert res_sms.status_code == 422, f"Expected 422 for sms_opt_in={val!r}, got {res_sms.status_code}: {res_sms.text}"
        assert "expected a boolean" in res_sms.text.lower() or "boolean" in res_sms.text.lower()

    # 3. Create a valid customer first
    valid_res = client.post(
        "/api/v1/customers",
        json={
            "name": "Vikas Kale",
            "phone": random_phone(),
            "email": f"vikas.{random.randint(1000, 9999)}@example.com",
            "address": "Pimpri, Pune - 411017",
            "whatsapp_opt_in": True,
            "sms_opt_in": False,
            "credit_limit": 0.00,
        },
        headers=headers_a,
    )
    assert valid_res.status_code == 201, valid_res.text
    cust_id = valid_res.json()["id"]

    # 4. Reject updating with invalid boolean "YES"
    update_res = client.put(
        f"/api/v1/customers/{cust_id}",
        json={"whatsapp_opt_in": "YES"},
        headers=headers_a,
    )
    assert update_res.status_code == 422, f"Expected 422 for update whatsapp_opt_in='YES', got {update_res.status_code}"
    assert "expected a boolean" in update_res.text.lower() or "boolean" in update_res.text.lower()


def test_create_customer_valid_booleans_accepted(tenant_a):
    headers_a, _ = tenant_a

    res = client.post(
        "/api/v1/customers",
        json={
            "name": "Anjali Deshmukh",
            "phone": random_phone(),
            "email": f"anjali.{random.randint(1000, 9999)}@example.com",
            "address": "Kothrud, Pune - 411038",
            "whatsapp_opt_in": False,
            "sms_opt_in": True,
            "credit_limit": 0.00,
        },
        headers=headers_a,
    )
    assert res.status_code == 201, res.text
    data = res.json()
    assert data["whatsapp_opt_in"] is False
    assert data["sms_opt_in"] is True


def test_create_customer_credit_limit_validation(tenant_a):
    headers_a, _ = tenant_a

    base_payload = {
        "name": "Credit Test Customer",
        "phone": random_phone(),
        "address": "Baner, Pune",
    }

    # 1. Valid credit limits: 0, 0.00, 5000, "10000.50"
    for valid_cl in [0, 0.00, "0", "0.00", 5000, "5000.00", 10000.50]:
        res = client.post(
            "/api/v1/customers",
            json={**base_payload, "phone": random_phone(), "credit_limit": valid_cl},
            headers=headers_a,
        )
        assert res.status_code == 201, f"Expected 201 for valid credit_limit '{valid_cl}', got {res.status_code}: {res.text}"
        data = res.json()
        assert float(data["credit_limit"]) == float(valid_cl)

    # 2. Missing credit_limit (omitted) rejected with 422
    missing_req = {**base_payload, "phone": random_phone()}
    missing_res = client.post("/api/v1/customers", json=missing_req, headers=headers_a)
    assert missing_res.status_code == 422, f"Expected 422 for missing credit_limit, got {missing_res.status_code}"
    assert "credit_limit" in missing_res.text

    # 3. Invalid random inputs rejected with 422
    invalid_credit_limits = [
        None,
        "",
        "   ",
        "null",
        "string",
        "none",
        "undefined",
        "test",
        "dummy",
        "sample",
        "placeholder",
        "nausomd",
        "n/a",
        "na",
        "@@#$%",
        "!@#$",
        "ppppp",
        "-----",
        "[[[]]]",
        '>?"{P:><L:"{:.',
        "12233abc",
        "HTDFFGHGKGKHK",
        True,
        False,
        -1,
        -500.00,
        "-100",
        10000000,
    ]

    for bad_cl in invalid_credit_limits:
        bad_req = {**base_payload, "phone": random_phone(), "credit_limit": bad_cl}
        bad_res = client.post("/api/v1/customers", json=bad_req, headers=headers_a)
        assert bad_res.status_code == 422, f"Expected 422 for invalid credit_limit '{bad_cl}', got {bad_res.status_code}: {bad_res.text}"


def test_create_customer_outstanding_balance_read_only_and_validation(tenant_a):
    headers_a, _ = tenant_a

    base_payload = {
        "name": "Balance Test Customer",
        "phone": random_phone(),
        "address": "Aundh, Pune",
        "credit_limit": 5000.00,
    }

    # 1. When outstanding_balance is omitted, system directly records 0.00
    res_omitted = client.post(
        "/api/v1/customers",
        json={**base_payload, "phone": random_phone()},
        headers=headers_a,
    )
    assert res_omitted.status_code == 201, res_omitted.text
    data_omitted = res_omitted.json()
    assert isinstance(data_omitted["outstanding_balance"], (int, float))
    assert not isinstance(data_omitted["outstanding_balance"], str)
    assert float(data_omitted["outstanding_balance"]) == 0.0

    # 2. OpenAPI schema should exclude outstanding_balance from request and expose it as number in response
    from app.main import app as fastapi_app
    openapi_schemas = fastapi_app.openapi()["components"]["schemas"]
    assert "outstanding_balance" not in openapi_schemas["CustomerCreate"]["properties"]
    resp_ob_schema = openapi_schemas["CustomerResponse"]["properties"]["outstanding_balance"]
    assert resp_ob_schema["type"] == "number"
    assert resp_ob_schema["default"] == 0.0

    # 3. Passing outstanding_balance in request body (including > credit_limit, 0, null, strings) is rejected with 422
    rejected_balances = [
        10000,
        5000.01,
        500,
        0,
        0.00,
        None,
        "",
        "   ",
        "0",
        "0.00",
        "100",
        "500.50",
        "string",
        "null",
        "none",
        "undefined",
        "test",
        "dummy",
        "sample",
        "placeholder",
        "nausomd",
        "n/a",
        "na",
        "@@#$%",
        "!@#$",
        "ppppp",
        "-----",
        "[[[]]]",
        '>?"{P:><L:"{:.',
        "12233abc",
        "HTDFFGHGKGKHK",
        True,
        False,
        -1,
        -500.00,
        "-100",
        10000000,
    ]

    for bad_bal in rejected_balances:
        bad_req = {**base_payload, "phone": random_phone(), "outstanding_balance": bad_bal}
        bad_res = client.post("/api/v1/customers", json=bad_req, headers=headers_a)
        assert bad_res.status_code == 422, f"Expected 422 for outstanding_balance '{bad_bal}', got {bad_res.status_code}: {bad_res.text}"


def test_customer_address_district_state_mismatch_blocked(tenant_a):
    headers_a, _ = tenant_a
    base_payload = {
        "name": "Chetan Hire",
        "email": random_email("chetan"),
        "birthday": "1998-05-15",
        "credit_limit": 5000.00,
        "whatsapp_opt_in": True,
        "sms_opt_in": True,
    }

    # 1. User screenshot exact case: Jaisalmer (Rajasthan district) + Maharashtra + GSTIN 27 (Maharashtra)
    resp_user = client.post(
        "/api/v1/customers",
        json={
            **base_payload,
            "phone": random_phone(),
            "address": "Kurandvad, jaisalmer, Maharashtra",
            "gstin": "27ABCDE1234F3Z8",
        },
        headers=headers_a,
    )
    assert resp_user.status_code == 422, f"Expected 422, got {resp_user.status_code}: {resp_user.text}"
    detail_str = str(resp_user.json())
    assert "District/City 'Jaisalmer' belongs to Rajasthan, but state is specified as 'Maharashtra'" in detail_str

    # 2. District vs State mismatch without GSTIN (e.g. Pune, Rajasthan)
    resp_pune_raj = client.post(
        "/api/v1/customers",
        json={
            **base_payload,
            "phone": random_phone(),
            "address": "123 MG Road, Pune, Rajasthan",
        },
        headers=headers_a,
    )
    assert resp_pune_raj.status_code == 422, f"Expected 422, got {resp_pune_raj.status_code}: {resp_pune_raj.text}"
    assert "District/City 'Pune' belongs to Maharashtra, but state is specified as 'Rajasthan'" in str(resp_pune_raj.json())

    # 3. GSTIN state mismatch: Address is Rajasthan (Jaisalmer), but GSTIN is 27 (Maharashtra)
    resp_gstin_mismatch = client.post(
        "/api/v1/customers",
        json={
            **base_payload,
            "phone": random_phone(),
            "address": "Shop 10, Jaisalmer, Rajasthan",
            "gstin": "27ABCDE1234F3Z8",
        },
        headers=headers_a,
    )
    assert resp_gstin_mismatch.status_code == 422, f"Expected 422, got {resp_gstin_mismatch.status_code}: {resp_gstin_mismatch.text}"
    assert "does not match GSTIN state 'Maharashtra'" in str(resp_gstin_mismatch.json())

    # 4. Conflicting multiple states in address
    resp_multi_state = client.post(
        "/api/v1/customers",
        json={
            **base_payload,
            "phone": random_phone(),
            "address": "123 Main Road, Maharashtra, Gujarat",
        },
        headers=headers_a,
    )
    assert resp_multi_state.status_code == 422, f"Expected 422, got {resp_multi_state.status_code}: {resp_multi_state.text}"
    assert "conflicting states" in str(resp_multi_state.json())

    # 5. Valid consistent address: Kurandvad, Kolhapur, Maharashtra with GSTIN 27
    resp_valid = client.post(
        "/api/v1/customers",
        json={
            **base_payload,
            "phone": random_phone(),
            "address": "Kurandvad, Kolhapur, Maharashtra",
            "gstin": "27ABCDE1234F3Z8",
        },
        headers=headers_a,
    )
    assert resp_valid.status_code == 201, f"Expected 201, got {resp_valid.status_code}: {resp_valid.text}"
    created_cust = resp_valid.json()
    assert created_cust["address"] == "Kurandvad, Kolhapur, Maharashtra"

    # 6. Customer update with district-state mismatch rejected with 422
    resp_update_bad = client.put(
        f"/api/v1/customers/{created_cust['id']}",
        json={"address": "Kurandvad, jaisalmer, Maharashtra"},
        headers=headers_a,
    )
    assert resp_update_bad.status_code == 422, f"Expected 422, got {resp_update_bad.status_code}: {resp_update_bad.text}"
    assert "District/City 'Jaisalmer' belongs to Rajasthan, but state is specified as 'Maharashtra'" in str(resp_update_bad.json())

    # 7. Exact user reported case: Address is Kolhapur (Maharashtra), GSTIN is 29 (Karnataka)
    resp_kolhapur_karnataka = client.post(
        "/api/v1/customers",
        json={
            **base_payload,
            "phone": random_phone(),
            "address": "Kolhapur",
            "gstin": "29ABCDE1634F3Z8",
        },
        headers=headers_a,
    )
    assert resp_kolhapur_karnataka.status_code == 422, f"Expected 422, got {resp_kolhapur_karnataka.status_code}: {resp_kolhapur_karnataka.text}"
    assert "does not match GSTIN state 'Karnataka'" in str(resp_kolhapur_karnataka.json())


def test_customer_ledger_payment_method_and_field_validation(tenant_a):
    headers_a, _ = tenant_a
    cust = create_test_customer(headers_a, name="Ledger Payment Cust", credit_limit=5000)

    # Empty, whitespace, null, placeholder, or unsupported payment_method -> 422
    for bad_method in ("", " ", "   ", None, "string", "crypto", "cheque", "123", 123, True):
        bad_resp = client.post(
            f"/api/v1/customers/{cust['id']}/ledger/payment",
            json={
                "amount": 100,
                "payment_method": bad_method,
                "reference_no": "REF-PAY-001",
                "notes": "Payment test note",
            },
            headers=headers_a,
        )
        assert bad_resp.status_code == 422, f"Must reject payment_method={bad_method!r}, got {bad_resp.status_code}"

    # String/invalid amount, empty reference_no, or empty notes -> 422
    assert client.post(
        f"/api/v1/customers/{cust['id']}/ledger/payment",
        json={"amount": "100", "payment_method": "cash"},
        headers=headers_a,
    ).status_code == 422
    assert client.post(
        f"/api/v1/customers/{cust['id']}/ledger/payment",
        json={"amount": 100, "payment_method": "cash", "reference_no": "   "},
        headers=headers_a,
    ).status_code == 422
    assert client.post(
        f"/api/v1/customers/{cust['id']}/ledger/payment",
        json={"amount": 100, "payment_method": "cash", "notes": "   "},
        headers=headers_a,
    ).status_code == 422

    # Valid case-insensitive / trimmed payment methods succeed (201)
    for good_method in ("cash", "UPI", "  card  ", "bank_transfer"):
        ok_resp = client.post(
            f"/api/v1/customers/{cust['id']}/ledger/payment",
            json={
                "amount": 50,
                "payment_method": good_method,
                "reference_no": f"PAY-{uuid.uuid4().hex[:6].upper()}",
                "notes": "Settling customer dues",
            },
            headers=headers_a,
        )
        assert ok_resp.status_code == 201, f"Expected 201 for {good_method!r}, got {ok_resp.status_code}: {ok_resp.text}"


def test_customer_ledger_pdf_future_and_invalid_dates_rejected(tenant_a):
    from datetime import datetime, timezone

    headers_a, _ = tenant_a
    cust = create_test_customer(headers_a, name="Ledger Date Cust", credit_limit=2000)

    today_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    past_date = (today_ist - timedelta(days=5)).isoformat()
    today_str = today_ist.isoformat()
    future_date = (today_ist + timedelta(days=10)).isoformat()

    # Future to_date rejected with 422 on both PDF and JSON ledger endpoints
    assert client.get(
        f"/api/v1/customers/{cust['id']}/ledger/pdf",
        params={"from_date": past_date, "to_date": future_date},
        headers=headers_a,
    ).status_code == 422

    assert client.get(
        f"/api/v1/customers/{cust['id']}/ledger",
        params={"from_date": past_date, "to_date": future_date},
        headers=headers_a,
    ).status_code == 422

    # Future from_date rejected with 422
    assert client.get(
        f"/api/v1/customers/{cust['id']}/ledger/pdf",
        params={"from_date": future_date},
        headers=headers_a,
    ).status_code == 422

    # Reversed range (from_date > to_date) rejected with 422
    assert client.get(
        f"/api/v1/customers/{cust['id']}/ledger/pdf",
        params={"from_date": today_str, "to_date": past_date},
        headers=headers_a,
    ).status_code == 422

    # Valid past..today range succeeds (200 %PDF)
    ok_pdf = client.get(
        f"/api/v1/customers/{cust['id']}/ledger/pdf",
        params={"from_date": past_date, "to_date": today_str},
        headers=headers_a,
    )
    assert ok_pdf.status_code == 200, ok_pdf.text
    assert ok_pdf.headers["content-type"] == "application/pdf"
    assert ok_pdf.content.startswith(b"%PDF")


def test_birthdays_customer_id_connectivity_and_latest_ordering(tenant_a, tenant_b):
    from datetime import datetime, timezone

    headers_a, _ = tenant_a
    headers_b, _ = tenant_b
    today_d = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    try:
        bday_today = today_d.replace(year=today_d.year - 25).isoformat()
    except ValueError:
        bday_today = today_d.replace(year=today_d.year - 25, day=28).isoformat()

    cust_old = create_test_customer(headers_a, name="Older Birthday", birthday=bday_today)
    cust_new = create_test_customer(headers_a, name="Latest Birthday", birthday=bday_today)
    cust_no_bday = create_test_customer(headers_a, name="No Birthday Cust")
    cust_other_bday = create_test_customer(headers_a, name="Jan Birthday", birthday="1995-01-15")

    # Default response orders latest matching customer first
    resp_default = client.get("/api/v1/customers/birthdays", headers=headers_a)
    assert resp_default.status_code == 200
    ids = [c["id"] for c in resp_default.json()]
    assert ids.index(cust_new["id"]) < ids.index(cust_old["id"])

    # Filter by specific customer_id returns that customer regardless of today's date
    resp_cid = client.get(f"/api/v1/customers/birthdays?customer_id={cust_other_bday['id']}", headers=headers_a)
    assert resp_cid.status_code == 200
    assert len(resp_cid.json()) == 1
    assert resp_cid.json()[0]["id"] == cust_other_bday["id"]

    # Customer without birthday returns structured message
    resp_none = client.get(f"/api/v1/customers/birthdays?customer_id={cust_no_bday['id']}", headers=headers_a)
    assert resp_none.status_code == 200
    assert resp_none.json()["data"] == []

    # Invalid / cross-tenant customer_id rejected
    assert client.get("/api/v1/customers/birthdays?customer_id=0", headers=headers_a).status_code == 422
    assert client.get("/api/v1/customers/birthdays?customer_id=999999", headers=headers_a).status_code == 404
    assert client.get(f"/api/v1/customers/birthdays?customer_id={cust_new['id']}", headers=headers_b).status_code == 404


def test_sms_notification_validations_and_valid_timestamps(tenant_a):
    headers_a, _ = tenant_a
    active_cust = create_test_customer(headers_a, name="SMS Valid Cust")
    inactive_cust = create_test_customer(headers_a, name="SMS Inactive Cust")
    client.delete(f"/api/v1/customers/{inactive_cust['id']}", headers=headers_a)

    # 1-char message rejected -> 422
    assert client.post(
        "/api/v1/customers/notifications/sms",
        json={"customer_id": active_cust["id"], "communication_type": "SMS", "message": "s"},
        headers=headers_a,
    ).status_code == 422

    # Whitespace channel rejected -> 422
    assert client.post(
        "/api/v1/customers/notifications/sms",
        json={"customer_id": active_cust["id"], "channel": " ", "communication_type": "SMS", "message": "Hello customer!"},
        headers=headers_a,
    ).status_code == 422

    # Inactive customer rejected -> 422
    assert client.post(
        "/api/v1/customers/notifications/sms",
        json={"customer_id": inactive_cust["id"], "communication_type": "SMS", "message": "Valid message body"},
        headers=headers_a,
    ).status_code == 422

    # Valid SMS returns non-null created_at and IST offset sent_at
    ok_resp = client.post(
        "/api/v1/customers/notifications/sms",
        json={"customer_id": active_cust["id"], "channel": "sms", "communication_type": "SMS", "message": "Your points were redeemed"},
        headers=headers_a,
    )
    assert ok_resp.status_code == 200, ok_resp.text
    body = ok_resp.json()
    assert body["created_at"] is not None
    assert body["sent_at"] is not None
    assert "+05:30" in body["sent_at"]
    assert "+05:30" in body["created_at"]


def test_send_ledger_pdf_rejects_inactive_and_missing_email(tenant_a):
    headers_a, _ = tenant_a
    inactive_cust = create_test_customer(headers_a, name="Inactive Ledger Cust")
    client.delete(f"/api/v1/customers/{inactive_cust['id']}", headers=headers_a)

    assert client.post(
        f"/api/v1/customers/{inactive_cust['id']}/send-ledger-pdf?channel=WHATSAPP",
        headers=headers_a,
    ).status_code == 422

    no_email_cust = create_test_customer(headers_a, name="No Email Ledger Cust", email=None)
    assert client.post(
        f"/api/v1/customers/{no_email_cust['id']}/send-ledger-pdf?channel=EMAIL",
        headers=headers_a,
    ).status_code == 422


def test_customer_analytics_date_validations_and_top_customers(tenant_a):
    from datetime import datetime, timezone

    headers_a, _ = tenant_a
    today_ist = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    past_date = (today_ist - timedelta(days=7)).isoformat()
    today_str = today_ist.isoformat()
    future_date = (today_ist + timedelta(days=10)).isoformat()
    too_old_date = "1990-01-01"

    endpoints = [
        "/api/v1/customers/customer-analytics/top-customers",
        "/api/v1/customers/customer-analytics/retention",
        "/api/v1/customers/customer-analytics/lifetime-value",
        "/api/v1/customers/customer-analytics/loyalty-report",
    ]
    for ep in endpoints:
        assert client.get(ep, params={"from_date": future_date}, headers=headers_a).status_code == 422
        assert client.get(ep, params={"to_date": future_date}, headers=headers_a).status_code == 422
        assert client.get(ep, params={"from_date": too_old_date}, headers=headers_a).status_code == 422
        assert client.get(ep, params={"from_date": today_str, "to_date": past_date}, headers=headers_a).status_code == 422
        assert client.get(ep, params={"from_date": past_date, "to_date": today_str}, headers=headers_a).status_code == 200

    # Non-date top-customers returns populated customer_id, customer_name, order_count
    cust = create_test_customer(headers_a, name="Analytics Top Cust")
    res_no_dates = client.get("/api/v1/customers/customer-analytics/top-customers?limit=45", headers=headers_a)
    assert res_no_dates.status_code == 200
    rows = res_no_dates.json()
    matched = [r for r in rows if r["customer_id"] == cust["id"]]
    assert len(matched) == 1
    assert matched[0]["customer_name"] == "Analytics Top Cust"
    assert matched[0]["order_count"] == 0








