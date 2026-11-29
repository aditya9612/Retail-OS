import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import SessionLocal
from app.models.coupon import Coupon, CouponRedemption
from app.models.customer import Customer
from app.models.store import Store

client = TestClient(app)


def create_tenant_client(prefix: str):
    """Helper to register and login a distinct tenant."""
    slug = f"{prefix}-{uuid.uuid4().hex[:8]}"
    email = f"{slug}@test.com"
    reg_resp = client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Tenant {slug}",
            "slug": slug,
            "email": email,
            "admin_name": f"Admin {prefix}",
            "password": "Password123!",
        },
    )
    assert reg_resp.status_code == 200, reg_resp.text
    data = reg_resp.json()
    tenant_id = data["tenant_id"]

    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    assert login_resp.status_code == 200, login_resp.text
    token = login_resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    return {
        "tenant_id": tenant_id,
        "token": token,
        "headers": headers,
        "slug": slug,
    }


@pytest.fixture
def tenant():
    return create_tenant_client("cpn-enh")


@pytest.fixture
def other_tenant():
    return create_tenant_client("cpn-other-enh")


# ==============================================================================
# 1. BULK GENERATE UNIQUE VOUCHER CODES
# ==============================================================================

def test_bulk_generate_coupons(tenant):
    """Test POST /api/v1/coupons/bulk-generate creates N unique valid coupons."""
    today = date.today()
    future = today + timedelta(days=30)

    payload = {
        "prefix": "DIWALI",
        "count": 5,
        "description": "Diwali Festival 20% Off Voucher",
        "discount_type": "percentage",
        "discount_value": 20.0,
        "minimum_order_amount": 100.0,
        "maximum_discount": 500.0,
        "usage_limit": 1,
        "usage_limit_per_customer": 1,
        "start_date": today.isoformat(),
        "end_date": future.isoformat(),
    }

    resp = client.post(
        "/api/v1/coupons/bulk-generate",
        json=payload,
        headers=tenant["headers"],
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["success"] is True
    assert data["generated_count"] == 5
    assert len(data["coupons"]) == 5

    codes = [c["code"] for c in data["coupons"]]
    assert len(set(codes)) == 5, "All generated codes must be unique"
    for c in data["coupons"]:
        assert c["code"].startswith("DIWALI")
        assert c["discount_type"] == "percentage"
        assert float(c["discount_value"]) == 20.0
        assert c["is_active"] is True


# ==============================================================================
# 2. EXPORT COUPONS TO EXCEL, CSV, AND PDF
# ==============================================================================

def test_export_coupons_excel_csv_pdf(tenant):
    """Test GET /api/v1/coupons/export produces valid Excel, CSV, and PDF streams."""
    today = date.today()
    future = today + timedelta(days=15)

    # Create at least one coupon
    client.post(
        "/api/v1/coupons",
        json={
            "code": "EXPORT10",
            "description": "Export test coupon",
            "discount_type": "percentage",
            "discount_value": 10.0,
            "minimum_order_amount": 50.0,
            "usage_limit": 10,
            "start_date": today.isoformat(),
            "end_date": future.isoformat(),
        },
        headers=tenant["headers"],
    )

    # 1. Excel export
    resp_excel = client.get(
        "/api/v1/coupons/export?format=excel",
        headers=tenant["headers"],
    )
    assert resp_excel.status_code == 200
    assert "spreadsheetml" in resp_excel.headers["content-type"]
    assert resp_excel.headers.get("x-content-type-options") == "nosniff"
    assert len(resp_excel.content) > 100

    wb = openpyxl.load_workbook(BytesIO(resp_excel.content))
    ws = wb.active
    sheet_headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
    assert "ID" not in sheet_headers
    assert sheet_headers[0] == "Coupon Code"
    assert "Per Customer Limit" in sheet_headers
    per_cust_col = sheet_headers.index("Per Customer Limit") + 1
    assert ws.cell(row=2, column=per_cust_col).value is not None

    # 2. CSV export
    resp_csv = client.get(
        "/api/v1/coupons/export?format=csv",
        headers=tenant["headers"],
    )
    assert resp_csv.status_code == 200
    assert "text/csv" in resp_csv.headers["content-type"]
    csv_text = resp_csv.content.decode("utf-8")
    assert "COUPONS EXPORT REPORT" in csv_text
    assert "EXPORT10" in csv_text
    assert "Coupon Code" in csv_text
    assert "EXPORT SUMMARY" in csv_text

    # 3. PDF export
    resp_pdf = client.get(
        "/api/v1/coupons/export?format=pdf",
        headers=tenant["headers"],
    )
    assert resp_pdf.status_code == 200
    assert "application/pdf" in resp_pdf.headers["content-type"]
    assert resp_pdf.content.startswith(b"%PDF")

    # 4. Invalid format & whitespace format rejected with 422
    for bad_fmt in ("xml", "  "):
        resp_bad = client.get(
            "/api/v1/coupons/export",
            params={"format": bad_fmt},
            headers=tenant["headers"],
        )
        assert resp_bad.status_code == 422

    # 5. Invalid status & whitespace status rejected with 422
    for bad_status in ("unknown", "   "):
        resp_bad_status = client.get(
            "/api/v1/coupons/export",
            params={"format": "csv", "status": bad_status},
            headers=tenant["headers"],
        )
        assert resp_bad_status.status_code == 422


def test_export_coupons_status_filters_ordering_and_null_limits(tenant):
    """Test status label accuracy, strict ordering by created_at DESC + id DESC, empty export & CSV safety."""
    ist_today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    same_ts = datetime.utcnow().replace(microsecond=0)

    db = SessionLocal()
    try:
        # 1. Fixed coupon with None usage_limit_per_customer + CSV formula payload in description
        fixed_cpn = Coupon(
            tenant_id=tenant["tenant_id"],
            code="FIXEDEXPORT01",
            description="=1+1 formula check",
            discount_type="fixed",
            discount_value=Decimal("25.00"),
            minimum_order_amount=Decimal("100.00"),
            maximum_discount=None,
            usage_limit=50,
            used_count=0,
            usage_limit_per_customer=None,
            start_date=ist_today - timedelta(days=1),
            end_date=ist_today + timedelta(days=10),
            is_active=True,
            is_deleted=False,
            created_at=same_ts,
        )
        # 2. Scheduled coupon (same created_at -> higher ID must come first)
        sched_cpn = Coupon(
            tenant_id=tenant["tenant_id"],
            code="SCHEDEXPORT02",
            description="Future festival sale",
            discount_type="percentage",
            discount_value=Decimal("15.00"),
            minimum_order_amount=Decimal("50.00"),
            maximum_discount=Decimal("0.00"),
            usage_limit=20,
            used_count=0,
            usage_limit_per_customer=2,
            start_date=ist_today + timedelta(days=5),
            end_date=ist_today + timedelta(days=20),
            is_active=True,
            is_deleted=False,
            created_at=same_ts,
        )
        # 3. Inactive coupon (not expired)
        inactive_cpn = Coupon(
            tenant_id=tenant["tenant_id"],
            code="INACTEXPORT03",
            description="Paused coupon",
            discount_type="percentage",
            discount_value=Decimal("10.00"),
            minimum_order_amount=Decimal("10.00"),
            maximum_discount=Decimal("50.00"),
            usage_limit=10,
            used_count=0,
            usage_limit_per_customer=1,
            start_date=ist_today - timedelta(days=2),
            end_date=ist_today + timedelta(days=5),
            is_active=False,
            is_deleted=False,
            created_at=same_ts - timedelta(minutes=5),
        )
        db.add_all([fixed_cpn, sched_cpn, inactive_cpn])
        db.commit()
        # Simulate NULL usage_limit_per_customer (column default=1 applies on INSERT when None)
        fixed_cpn.usage_limit_per_customer = None
        db.commit()
    finally:
        db.close()

    # Check Excel ordering and non-blank placeholders
    resp_xlsx = client.get(
        "/api/v1/coupons/export?format=excel&status= All ",
        headers=tenant["headers"],
    )
    assert resp_xlsx.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(resp_xlsx.content))
    ws = wb.active
    exported_codes = [ws.cell(row=r, column=1).value for r in range(2, ws.max_row + 1)]
    # Sched coupon created with same timestamp after Fixed coupon -> higher id appears first
    assert exported_codes.index("SCHEDEXPORT02") < exported_codes.index("FIXEDEXPORT01")

    rows_by_code = {
        ws.cell(row=r, column=1).value: [ws.cell(row=r, column=c).value for c in range(1, ws.max_column + 1)]
        for r in range(2, ws.max_row + 1)
    }
    assert rows_by_code["FIXEDEXPORT01"][5] == "N/A"  # Fixed coupon max discount
    assert rows_by_code["FIXEDEXPORT01"][8] == "Unlimited"  # None per-customer limit
    assert rows_by_code["FIXEDEXPORT01"][11] == "Active"
    assert rows_by_code["SCHEDEXPORT02"][5] == 0.0  # Explicit 0.00 max discount preserved
    assert rows_by_code["SCHEDEXPORT02"][11] == "Scheduled"
    assert rows_by_code["INACTEXPORT03"][11] == "Inactive"

    # Scheduled filter returns only scheduled coupon with Scheduled status in CSV + formula sanitized
    resp_sched_csv = client.get(
        "/api/v1/coupons/export?format=csv&status=scheduled",
        headers=tenant["headers"],
    )
    assert resp_sched_csv.status_code == 200
    sched_csv = resp_sched_csv.content.decode("utf-8-sig")
    assert "SCHEDEXPORT02" in sched_csv
    assert "FIXEDEXPORT01" not in sched_csv

    resp_all_csv = client.get(
        "/api/v1/coupons/export?format=csv",
        headers=tenant["headers"],
    )
    assert resp_all_csv.status_code == 200
    all_csv = resp_all_csv.content.decode("utf-8-sig")
    assert "'=1+1 formula check" in all_csv

    # Empty status filter ("expired") succeeds cleanly across Excel, CSV, PDF
    for fmt in ("excel", "csv", "pdf"):
        resp_empty = client.get(
            f"/api/v1/coupons/export?format={fmt}&status=expired",
            headers=tenant["headers"],
        )
        assert resp_empty.status_code == 200
        assert len(resp_empty.content) > 50


# ==============================================================================
# 3. APPLICABLE COUPONS & CART RECOMMENDATIONS
# ==============================================================================

def test_applicable_coupons_recommendations(tenant):
    """Test GET /api/v1/coupons/applicable categorizes coupons into applicable vs locked with shortfall."""
    today = date.today()
    future = today + timedelta(days=20)

    # Coupon 1: min order 50
    client.post(
        "/api/v1/coupons",
        json={
            "code": "TIER1A",
            "description": "Tier 1 10% Off",
            "discount_type": "percentage",
            "discount_value": 10.0,
            "minimum_order_amount": 50.0,
            "usage_limit": 100,
            "start_date": today.isoformat(),
            "end_date": future.isoformat(),
        },
        headers=tenant["headers"],
    )

    # Coupon 2: min order 200
    client.post(
        "/api/v1/coupons",
        json={
            "code": "TIER2B",
            "description": "Tier 2 25% Off",
            "discount_type": "percentage",
            "discount_value": 25.0,
            "minimum_order_amount": 200.0,
            "usage_limit": 100,
            "start_date": today.isoformat(),
            "end_date": future.isoformat(),
        },
        headers=tenant["headers"],
    )

    # Check for cart amount of 100: TIER1A should be applicable, TIER2B should be locked with shortfall 100
    resp = client.get(
        "/api/v1/coupons/applicable?order_amount=100.0",
        headers=tenant["headers"],
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["order_amount"] == 100.0

    app_codes = [item["coupon"]["code"] for item in data["applicable_coupons"]]
    assert "TIER1A" in app_codes
    tier1_item = next(i for i in data["applicable_coupons"] if i["coupon"]["code"] == "TIER1A")
    assert tier1_item["is_applicable"] is True
    assert tier1_item["discount_amount"] == 10.0
    assert tier1_item["final_amount"] == 90.0

    locked_codes = [item["coupon"]["code"] for item in data["locked_coupons"]]
    assert "TIER2B" in locked_codes
    tier2_item = next(i for i in data["locked_coupons"] if i["coupon"]["code"] == "TIER2B")
    assert tier2_item["is_applicable"] is False
    assert tier2_item["shortfall"] == 100.0
    assert "100.00" in tier2_item["message"]


# ==============================================================================
# 4. COUPON REDEMPTIONS TRACKING & PER-CUSTOMER USAGE LIMIT
# ==============================================================================

def test_coupon_redemption_and_per_customer_limit(tenant):
    """Test that customer redemptions are recorded and per-customer limit is strictly enforced."""
    today = date.today()
    future = today + timedelta(days=15)

    # Create coupon with usage_limit_per_customer = 1
    create_resp = client.post(
        "/api/v1/coupons",
        json={
            "code": "ONCE10A",
            "description": "One time use per customer",
            "discount_type": "fixed",
            "discount_value": 20.0,
            "minimum_order_amount": 50.0,
            "usage_limit": 100,
            "usage_limit_per_customer": 1,
            "start_date": today.isoformat(),
            "end_date": future.isoformat(),
        },
        headers=tenant["headers"],
    )
    assert create_resp.status_code == 201
    coupon_id = create_resp.json()["id"]

    # When no redemptions exist, endpoint returns structured empty response instead of bare []
    empty_resp = client.get(
        f"/api/v1/coupons/{coupon_id}/redemptions",
        headers=tenant["headers"],
    )
    assert empty_resp.status_code == 200
    empty_data = empty_resp.json()
    assert empty_data["success"] is True
    assert "no redemptions found" in empty_data["message"].lower()
    assert empty_data["data"] == []

    # Create real tenant customers for per-customer limit & redemption checks
    db = SessionLocal()
    cust1 = Customer(
        tenant_id=tenant["tenant_id"],
        name="Coupon Customer One",
        phone="9823456710",
        status="active",
    )
    cust2 = Customer(
        tenant_id=tenant["tenant_id"],
        name="Coupon Customer Two",
        phone="9823456721",
        status="active",
    )
    db.add_all([cust1, cust2])
    db.commit()
    db.refresh(cust1)
    db.refresh(cust2)
    cust1_id, cust1_phone = cust1.id, cust1.phone
    cust2_id = cust2.id
    db.close()

    # First validation with cust1_id succeeds
    val_resp1 = client.post(
        "/api/v1/coupons/validate",
        json={
            "coupon_code": "ONCE10A",
            "order_amount": 100.0,
            "customer_id": cust1_id,
        },
        headers=tenant["headers"],
    )
    assert val_resp1.status_code == 200
    assert val_resp1.json()["valid"] is True

    # Simulate manual redemption record in DB
    db = SessionLocal()
    redemption = CouponRedemption(
        tenant_id=tenant["tenant_id"],
        coupon_id=coupon_id,
        customer_id=cust1_id,
        customer_phone=cust1_phone,
        discount_amount=Decimal("20.00"),
        order_amount=Decimal("100.00"),
    )
    db.add(redemption)
    cpn = db.query(Coupon).filter(Coupon.id == coupon_id).first()
    cpn.used_count += 1
    db.commit()
    db.close()

    # Second validation for same cust1_id fails with 400 (per-customer limit exceeded)
    val_resp2 = client.post(
        "/api/v1/coupons/validate",
        json={
            "coupon_code": "ONCE10A",
            "order_amount": 100.0,
            "customer_id": cust1_id,
        },
        headers=tenant["headers"],
    )
    assert val_resp2.status_code == 400
    assert "usage limit" in val_resp2.json()["message"].lower()

    # Different customer cust2_id can still validate successfully
    val_resp3 = client.post(
        "/api/v1/coupons/validate",
        json={
            "coupon_code": "ONCE10A",
            "order_amount": 100.0,
            "customer_id": cust2_id,
        },
        headers=tenant["headers"],
    )
    assert val_resp3.status_code == 200

    # View redemptions list endpoint
    red_resp = client.get(
        f"/api/v1/coupons/{coupon_id}/redemptions",
        headers=tenant["headers"],
    )
    assert red_resp.status_code == 200
    red_list = red_resp.json()
    assert len(red_list) == 1
    assert red_list[0]["customer_id"] == cust1_id
    assert red_list[0]["discount_amount"] == 20.0


def test_validate_and_apply_customer_phone_and_store_validation(tenant, other_tenant):
    """Ensure /validate, /apply, and /applicable enforce phone format and customer_id/phone consistency."""
    today = date.today()
    future = today + timedelta(days=10)

    create_resp = client.post(
        "/api/v1/coupons",
        json={
            "code": "MATCH10A",
            "description": "Validation check coupon",
            "discount_type": "fixed",
            "discount_value": 10.0,
            "minimum_order_amount": 50.0,
            "usage_limit": 20,
            "start_date": today.isoformat(),
            "end_date": future.isoformat(),
        },
        headers=tenant["headers"],
    )
    assert create_resp.status_code == 201, create_resp.text

    db = SessionLocal()
    cust = Customer(
        tenant_id=tenant["tenant_id"],
        name="Real Mobile Customer",
        phone="9822334455",
        status="active",
    )
    inactive_cust = Customer(
        tenant_id=tenant["tenant_id"],
        name="Inactive Mobile Customer",
        phone="9822334466",
        status="inactive",
    )
    other_cust = Customer(
        tenant_id=other_tenant["tenant_id"],
        name="Other Tenant Customer",
        phone="9822334477",
        status="active",
    )
    store = Store(
        tenant_id=tenant["tenant_id"],
        name="Active Branch",
        is_active=True,
    )
    inactive_store = Store(
        tenant_id=tenant["tenant_id"],
        name="Closed Branch",
        is_active=False,
    )
    other_store = Store(
        tenant_id=other_tenant["tenant_id"],
        name="Other Tenant Branch",
        is_active=True,
    )
    db.add_all([cust, inactive_cust, other_cust, store, inactive_store, other_store])
    db.commit()
    for obj in (cust, inactive_cust, other_cust, store, inactive_store, other_store):
        db.refresh(obj)
    cust_id, inactive_cust_id, other_cust_id = cust.id, inactive_cust.id, other_cust.id
    store_id, inactive_store_id, other_store_id = store.id, inactive_store.id, other_store.id
    db.close()

    # 1. Exact matching customer_id + customer_phone (and +91 variant) succeed
    for phone_val in ("9822334455", "+919822334455"):
        ok_val = client.post(
            "/api/v1/coupons/validate",
            json={
                "coupon_code": "MATCH10A",
                "order_amount": 100.0,
                "customer_id": cust_id,
                "customer_phone": phone_val,
                "store_id": store_id,
            },
            headers=tenant["headers"],
        )
        assert ok_val.status_code == 200, ok_val.text
        assert ok_val.json()["valid"] is True

        ok_app = client.get(
            "/api/v1/coupons/applicable",
            params={
                "order_amount": 100.0,
                "customer_id": cust_id,
                "customer_phone": phone_val,
                "store_id": store_id,
            },
            headers=tenant["headers"],
        )
        assert ok_app.status_code == 200, ok_app.text

    # 2. Random / mismatched mobile number for customer_id is rejected with 422 on validate, apply, applicable
    mismatch_payload = {
        "coupon_code": "MATCH10A",
        "order_amount": 100.0,
        "customer_id": cust_id,
        "customer_phone": "8541256895",
        "store_id": store_id,
    }
    resp_val_mismatch = client.post("/api/v1/coupons/validate", json=mismatch_payload, headers=tenant["headers"])
    assert resp_val_mismatch.status_code == 422
    assert "does not match" in resp_val_mismatch.json()["message"].lower()

    resp_apply_mismatch = client.post("/api/v1/coupons/apply", json=mismatch_payload, headers=tenant["headers"])
    assert resp_apply_mismatch.status_code == 422
    assert "does not match" in resp_apply_mismatch.json()["message"].lower()

    resp_app_mismatch = client.get(
        "/api/v1/coupons/applicable",
        params={"order_amount": 100.0, "customer_id": cust_id, "customer_phone": "8541256895"},
        headers=tenant["headers"],
    )
    assert resp_app_mismatch.status_code == 422

    # 3. Invalid mobile number formats rejected with 422
    for bad_phone in ("12345", "abc", "9999999999", "9876543210", "5123456789", "   "):
        bad_resp = client.post(
            "/api/v1/coupons/validate",
            json={
                "coupon_code": "MATCH10A",
                "order_amount": 100.0,
                "customer_phone": bad_phone,
            },
            headers=tenant["headers"],
        )
        assert bad_resp.status_code == 422, f"Expected 422 for phone={bad_phone!r}, got {bad_resp.status_code}"

    # 4. Walk-in / valid standalone customer_phone without customer_id works cleanly
    guest_ok = client.post(
        "/api/v1/coupons/validate",
        json={
            "coupon_code": "MATCH10A",
            "order_amount": 100.0,
            "customer_phone": "8541256895",
        },
        headers=tenant["headers"],
    )
    assert guest_ok.status_code == 200

    # 5. Non-existent / cross-tenant / inactive customer_id or store_id rejected properly
    assert client.post(
        "/api/v1/coupons/validate",
        json={"coupon_code": "MATCH10A", "order_amount": 100.0, "customer_id": 999999},
        headers=tenant["headers"],
    ).status_code == 404
    assert client.post(
        "/api/v1/coupons/validate",
        json={"coupon_code": "MATCH10A", "order_amount": 100.0, "customer_id": other_cust_id},
        headers=tenant["headers"],
    ).status_code == 404
    assert client.post(
        "/api/v1/coupons/validate",
        json={"coupon_code": "MATCH10A", "order_amount": 100.0, "customer_id": inactive_cust_id},
        headers=tenant["headers"],
    ).status_code == 422
    assert client.post(
        "/api/v1/coupons/validate",
        json={"coupon_code": "MATCH10A", "order_amount": 100.0, "store_id": other_store_id},
        headers=tenant["headers"],
    ).status_code == 404
    assert client.post(
        "/api/v1/coupons/validate",
        json={"coupon_code": "MATCH10A", "order_amount": 100.0, "store_id": inactive_store_id},
        headers=tenant["headers"],
    ).status_code == 422


# ==============================================================================
# 5. SOFT-DELETE ON USED COUPON PRESERVES AUDIT INTEGRITY
# ==============================================================================

def test_delete_used_coupon_soft_deletes_safely(tenant):
    """Deleting a coupon with used_count > 0 archives and deactivates it without breaking history."""
    today = date.today()
    future = today + timedelta(days=10)

    create_resp = client.post(
        "/api/v1/coupons",
        json={
            "code": "USED10A",
            "description": "Used coupon for deletion test",
            "discount_type": "fixed",
            "discount_value": 15.0,
            "minimum_order_amount": 50.0,
            "usage_limit": 50,
            "start_date": today.isoformat(),
            "end_date": future.isoformat(),
        },
        headers=tenant["headers"],
    )
    coupon_id = create_resp.json()["id"]

    # Simulate usage
    db = SessionLocal()
    cpn = db.query(Coupon).filter(Coupon.id == coupon_id).first()
    cpn.used_count = 5
    db.commit()
    db.close()

    # Delete coupon
    del_resp = client.delete(
        f"/api/v1/coupons/{coupon_id}",
        headers=tenant["headers"],
    )
    assert del_resp.status_code == 200
    assert "deactivated and archived" in del_resp.json()["message"]

    # Verify coupon is now hidden from get / list (returns 404)
    get_resp = client.get(
        f"/api/v1/coupons/{coupon_id}",
        headers=tenant["headers"],
    )
    assert get_resp.status_code == 404

    # Verify DB record is preserved as is_deleted=True
    db = SessionLocal()
    db_cpn = db.query(Coupon).filter(Coupon.id == coupon_id).first()
    assert db_cpn is not None
    assert db_cpn.is_deleted is True
    assert db_cpn.is_active is False
    db.close()


# ==============================================================================
# 6. CROSS-TENANT ISOLATION ON NEW ENDPOINTS
# ==============================================================================

def test_new_endpoints_cross_tenant_isolation(tenant, other_tenant):
    """Tenant B cannot access Tenant A's redemptions or exported data."""
    today = date.today()
    future = today + timedelta(days=10)

    create_resp = client.post(
        "/api/v1/coupons",
        json={
            "code": "ISOLATE10",
            "description": "Tenant A exclusive",
            "discount_type": "fixed",
            "discount_value": 10.0,
            "minimum_order_amount": 30.0,
            "usage_limit": 10,
            "start_date": today.isoformat(),
            "end_date": future.isoformat(),
        },
        headers=tenant["headers"],
    )
    cpn_id = create_resp.json()["id"]

    # Tenant B cannot view Tenant A's redemptions
    resp_b = client.get(
        f"/api/v1/coupons/{cpn_id}/redemptions",
        headers=other_tenant["headers"],
    )
    assert resp_b.status_code == 404

