import uuid
from decimal import Decimal
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import SessionLocal
from app.models.category import Category
from app.models.product import Product

client = TestClient(app)


@pytest.fixture
def tenant_fixture():
    slug = f"cat-{uuid.uuid4().hex[:8]}"
    email = f"owner-{slug}@example.com"
    reg = client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Store {slug}",
            "slug": slug,
            "email": email,
            "admin_name": "Category Admin",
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
    from app.models.user import User
    user = db.query(User).filter(User.email == email).first()
    tenant_id = user.tenant_id
    db.close()

    return {"headers": headers, "tenant_id": tenant_id}


# =====================================================================
# 1. GET /api/v1/categories
# =====================================================================

def test_list_categories_empty_returns_wrapper(tenant_fixture):
    headers = tenant_fixture["headers"]
    resp = client.get("/api/v1/categories", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    assert body["message"] == "No categories found"
    assert body["data"] == []


def test_list_categories_with_data_and_tenant_isolation(tenant_fixture):
    headers_a = tenant_fixture["headers"]
    tenant_id_a = tenant_fixture["tenant_id"]

    # Create category for Tenant A
    create_resp = client.post(
        "/api/v1/categories",
        json={"name": "Beverages", "description": "Tea, coffee, juices"},
        headers=headers_a,
    )
    assert create_resp.status_code == 201, create_resp.text
    cat_a = create_resp.json()

    # List categories for Tenant A
    resp_a = client.get("/api/v1/categories", headers=headers_a)
    assert resp_a.status_code == 200
    body_a = resp_a.json()
    assert body_a["success"] is True
    assert body_a["message"] == "Categories retrieved successfully"
    assert len(body_a["data"]) >= 1
    assert any(c["id"] == cat_a["id"] for c in body_a["data"])

    # Register Tenant B
    slug_b = f"catb-{uuid.uuid4().hex[:8]}"
    email_b = f"owner-{slug_b}@example.com"
    client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Store {slug_b}",
            "slug": slug_b,
            "email": email_b,
            "admin_name": "Admin B",
            "password": "Password123!",
        },
    )
    login_b = client.post(
        "/api/v1/auth/login",
        json={"email": email_b, "password": "Password123!"},
    )
    headers_b = {"Authorization": f"Bearer {login_b.json()['access_token']}"}

    # Tenant B should NOT see Tenant A's category
    resp_b = client.get("/api/v1/categories", headers=headers_b)
    assert resp_b.status_code == 200
    body_b = resp_b.json()
    assert body_b["success"] is True
    assert not any(c["id"] == cat_a["id"] for c in body_b["data"])


# =====================================================================
# 2. POST /api/v1/categories
# =====================================================================

def test_create_category_valid_names(tenant_fixture):
    headers = tenant_fixture["headers"]
    valid_names = [
        "Beverages",
        "Personal Care Products",
        "Electronic Induction Cooker",
        "Fresh Fruits",
        "Dairy Products",
        "Home Appliances",
        "Television Sets",
        "USB Accessories",
        "Shoes and Footwear",
    ]
    for name in valid_names:
        resp = client.post(
            "/api/v1/categories",
            json={"name": name, "description": "Valid description for testing"},
            headers=headers,
        )
        assert resp.status_code == 201, f"Failed for name: {name}, error: {resp.text}"
        data = resp.json()
        assert data["name"] == name
        assert data["id"] > 0
        assert data["tenant_id"] == tenant_fixture["tenant_id"]


def test_create_category_no_extra_fields(tenant_fixture):
    headers = tenant_fixture["headers"]
    resp = client.post(
        "/api/v1/categories",
        json={"name": "Stationery Supplies", "description": "Office and desk items"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["name"] == "Stationery Supplies"
    assert "id" in data
    assert "tenant_id" in data
    assert "parent_name" not in data, "parent_name should not be returned in create category response"
    assert "product_count" not in data, "product_count should not be returned in create category response"
    assert "subcategory_count" not in data, "subcategory_count should not be returned in create category response"


def test_create_category_reject_invalid_names(tenant_fixture):
    headers = tenant_fixture["headers"]
    invalid_names = [
        "",
        "   ",
        "string",
        "null",
        "none",
        "undefined",
        "----",
        "---",
        "- - -",
        "1234",
        "999",
        "@#$%^",
        "!@#$%",
        "test",
        "sample",
        "PP",
        "AAA",
        "0@0P0",
        "--",
        "[Category]",
        "{Category}",
        "(Category)",
        "Category // Sub",
        "Category ??",
        "<<Category>>",
        "Category || Sub",
        "Category \\ Sub",
        "Cat,,,Sub",
        "67hgjhj&-2456",
        "&--",
        "Category &- Sub",
        "Category -& Sub",
        "jhjkh88800soaps",
        "life boy soap&-soap",
        "4K TVs",
        "Shoes 2026",
    ]
    for name in invalid_names:
        resp = client.post(
            "/api/v1/categories",
            json={"name": name, "description": "Some description"},
            headers=headers,
        )
        assert resp.status_code == 422, f"Expected 422 for invalid name '{name}', got {resp.status_code}"

    # Test null name
    resp_null = client.post(
        "/api/v1/categories",
        json={"name": None, "description": "Some description"},
        headers=headers,
    )
    assert resp_null.status_code == 422


def test_create_category_description_validation(tenant_fixture):
    headers = tenant_fixture["headers"]

    # Valid descriptions
    valid_descs = [
        "Fresh beverages and soft drinks",
        "Daily household and personal care products",
        "Kitchen appliances and cooking equipment",
    ]
    suffixes = ["First", "Second", "Third", "Fourth", "Fifth", "Sixth", "Seventh", "Eighth", "Ninth", "Tenth", "Eleventh", "Twelfth"]
    for idx, desc in enumerate(valid_descs):
        letter_suffix = "".join([c for c in uuid.uuid4().hex if c.isalpha()])[:6] or "abc"
        resp = client.post(
            "/api/v1/categories",
            json={"name": f"Valid Category {letter_suffix} {suffixes[idx]}", "description": desc},
            headers=headers,
        )
        assert resp.status_code == 201, f"Failed for valid desc: {desc}"

    # Invalid descriptions
    invalid_descs = [
        "",
        "   ",
        "string",
        "null",
        "none",
        "undefined",
        "----",
        "@#$%^",
        "1234",
        "0@0P0",
        "aaaaa",
    ]
    for idx, desc in enumerate(invalid_descs):
        letter_suffix = "".join([c for c in uuid.uuid4().hex if c.isalpha()])[:6] or "abc"
        resp = client.post(
            "/api/v1/categories",
            json={"name": f"Invalid Test Category {letter_suffix} {suffixes[idx]}", "description": desc},
            headers=headers,
        )
        assert resp.status_code == 422, f"Expected 422 for invalid desc '{desc}', got {resp.status_code}"


def test_create_category_parent_validation(tenant_fixture):
    headers = tenant_fixture["headers"]

    # Invalid parent_id values (0, negative, float, string) -> 422
    assert client.post("/api/v1/categories", json={"name": "Subcat", "parent_id": 0}, headers=headers).status_code == 422
    assert client.post("/api/v1/categories", json={"name": "Subcat", "parent_id": -5}, headers=headers).status_code == 422
    assert client.post("/api/v1/categories", json={"name": "Subcat", "parent_id": 1.5}, headers=headers).status_code == 422
    assert client.post("/api/v1/categories", json={"name": "Subcat", "parent_id": "abc"}, headers=headers).status_code == 422

    # Non-existing parent_id -> 404
    resp_nonexistent = client.post(
        "/api/v1/categories",
        json={"name": "Subcat", "parent_id": 999999},
        headers=headers,
    )
    assert resp_nonexistent.status_code == 404

    # Valid parent_id -> 201
    parent_resp = client.post(
        "/api/v1/categories",
        json={"name": "Parent Category"},
        headers=headers,
    )
    assert parent_resp.status_code == 201
    parent_id = parent_resp.json()["id"]

    child_resp = client.post(
        "/api/v1/categories",
        json={"name": "Child Category", "parent_id": parent_id},
        headers=headers,
    )
    assert child_resp.status_code == 201
    assert child_resp.json()["parent_id"] == parent_id

    # Invalid subcategory name (e.g. "life boy soap&-soap") -> 422
    assert client.post(
        "/api/v1/categories",
        json={"name": "life boy soap&-soap", "parent_id": parent_id},
        headers=headers,
    ).status_code == 422


def test_create_category_duplicate_name_within_same_tenant_rejected(tenant_fixture):
    headers = tenant_fixture["headers"]

    # 1. First creation succeeds
    resp1 = client.post(
        "/api/v1/categories",
        json={"name": "Beauty & Personal Care", "description": "Skin and hair items"},
        headers=headers,
    )
    assert resp1.status_code == 201, resp1.text

    # 2. Duplicate creation with exact same name -> 409 Conflict
    resp_dup = client.post(
        "/api/v1/categories",
        json={"name": "Beauty & Personal Care", "description": "Another description"},
        headers=headers,
    )
    assert resp_dup.status_code == 409, f"Expected 409 Conflict, got {resp_dup.status_code}: {resp_dup.text}"
    assert "already exists" in resp_dup.text

    # 3. Duplicate creation with different case (case-insensitive) -> 409 Conflict
    resp_case = client.post(
        "/api/v1/categories",
        json={"name": "beauty & personal care", "description": "Different case"},
        headers=headers,
    )
    assert resp_case.status_code == 409
    assert "already exists" in resp_case.text


def test_create_category_same_name_different_tenants_allowed(tenant_fixture):
    headers_a = tenant_fixture["headers"]

    # Tenant A creates "Home & Living"
    resp_a = client.post(
        "/api/v1/categories",
        json={"name": "Home & Living", "description": "Furniture and decor"},
        headers=headers_a,
    )
    assert resp_a.status_code == 201

    # Register Tenant B
    slug_b = f"cat-dup-{uuid.uuid4().hex[:8]}"
    email_b = f"owner-{slug_b}@example.com"
    client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Store {slug_b}",
            "slug": slug_b,
            "email": email_b,
            "admin_name": "Admin B",
            "password": "Password123!",
        },
    )
    login_b = client.post(
        "/api/v1/auth/login",
        json={"email": email_b, "password": "Password123!"},
    )
    headers_b = {"Authorization": f"Bearer {login_b.json()['access_token']}"}

    # Tenant B creates "Home & Living" -> 201 (Allowed across different tenants)
    resp_b = client.post(
        "/api/v1/categories",
        json={"name": "Home & Living", "description": "Decor items for Tenant B"},
        headers=headers_b,
    )
    assert resp_b.status_code == 201


def test_update_category_duplicate_name_rejected(tenant_fixture):
    headers = tenant_fixture["headers"]

    # Create Category 1
    resp1 = client.post(
        "/api/v1/categories",
        json={"name": "Stationery Items"},
        headers=headers,
    )
    assert resp1.status_code == 201
    cat1_id = resp1.json()["id"]

    # Create Category 2
    resp2 = client.post(
        "/api/v1/categories",
        json={"name": "Sports Gear"},
        headers=headers,
    )
    assert resp2.status_code == 201
    cat2_id = resp2.json()["id"]

    # Update Category 2 to have Category 1's name -> 409 Conflict
    resp_update_dup = client.put(
        f"/api/v1/categories/{cat2_id}",
        json={"name": "Stationery Items"},
        headers=headers,
    )
    assert resp_update_dup.status_code == 409
    assert "already exists" in resp_update_dup.text

    # Update Category 2 keeping its own name -> 200 OK
    resp_update_same = client.put(
        f"/api/v1/categories/{cat2_id}",
        json={"name": "Sports Gear", "description": "Updated sports description"},
        headers=headers,
    )
    assert resp_update_same.status_code == 200


def test_create_category_cross_tenant_parent(tenant_fixture):
    headers_a = tenant_fixture["headers"]

    # Register Tenant B
    slug_b = f"catb-{uuid.uuid4().hex[:8]}"
    email_b = f"owner-{slug_b}@example.com"
    client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Store {slug_b}",
            "slug": slug_b,
            "email": email_b,
            "admin_name": "Admin B",
            "password": "Password123!",
        },
    )
    login_b = client.post(
        "/api/v1/auth/login",
        json={"email": email_b, "password": "Password123!"},
    )
    headers_b = {"Authorization": f"Bearer {login_b.json()['access_token']}"}

    # Tenant B creates a category
    cat_b = client.post(
        "/api/v1/categories",
        json={"name": "Tenant B Parent"},
        headers=headers_b,
    ).json()

    # Tenant A attempts to use Tenant B's category as parent -> 404
    resp_cross = client.post(
        "/api/v1/categories",
        json={"name": "Tenant A Child", "parent_id": cat_b["id"]},
        headers=headers_a,
    )
    assert resp_cross.status_code == 404


# =====================================================================
# 3. GET /api/v1/categories/{category_id}
# =====================================================================

def test_get_category_by_id_valid(tenant_fixture):
    headers = tenant_fixture["headers"]
    create_resp = client.post(
        "/api/v1/categories",
        json={"name": "Electronics", "description": "Gadgets and tech"},
        headers=headers,
    )
    cat_id = create_resp.json()["id"]

    resp = client.get(f"/api/v1/categories/{cat_id}", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == cat_id
    assert data["name"] == "Electronics"
    assert data["description"] == "Gadgets and tech"


def test_get_category_by_id_validation(tenant_fixture):
    headers = tenant_fixture["headers"]

    # category_id = 0 -> 422
    assert client.get("/api/v1/categories/0", headers=headers).status_code == 422

    # negative ID -> 422
    assert client.get("/api/v1/categories/-1", headers=headers).status_code == 422

    # decimal ID -> 422
    assert client.get("/api/v1/categories/1.5", headers=headers).status_code == 422

    # text ID -> 422
    assert client.get("/api/v1/categories/abc", headers=headers).status_code == 422

    # valid positive but non-existing -> 404
    resp_404 = client.get("/api/v1/categories/999999", headers=headers)
    assert resp_404.status_code == 404


def test_get_category_by_id_cross_tenant(tenant_fixture):
    headers_a = tenant_fixture["headers"]

    slug_b = f"catb-{uuid.uuid4().hex[:8]}"
    email_b = f"owner-{slug_b}@example.com"
    client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Store {slug_b}",
            "slug": slug_b,
            "email": email_b,
            "admin_name": "Admin B",
            "password": "Password123!",
        },
    )
    login_b = client.post(
        "/api/v1/auth/login",
        json={"email": email_b, "password": "Password123!"},
    )
    headers_b = {"Authorization": f"Bearer {login_b.json()['access_token']}"}

    cat_b = client.post(
        "/api/v1/categories",
        json={"name": "Tenant B Private Category"},
        headers=headers_b,
    ).json()

    # Tenant A attempts to get Tenant B's category -> 404
    resp_cross = client.get(f"/api/v1/categories/{cat_b['id']}", headers=headers_a)
    assert resp_cross.status_code == 404


# =====================================================================
# 4. PUT /api/v1/categories/{category_id}
# =====================================================================

def test_update_category_valid(tenant_fixture):
    headers = tenant_fixture["headers"]
    cat = client.post(
        "/api/v1/categories",
        json={"name": "Original Category", "description": "Original desc"},
        headers=headers,
    ).json()

    update_resp = client.put(
        f"/api/v1/categories/{cat['id']}",
        json={"name": "Updated Category", "description": "Updated description"},
        headers=headers,
    )
    assert update_resp.status_code == 200, update_resp.text
    updated = update_resp.json()
    assert updated["id"] == cat["id"]
    assert updated["name"] == "Updated Category"
    assert updated["description"] == "Updated description"


def test_update_category_validation(tenant_fixture):
    headers = tenant_fixture["headers"]
    cat = client.post(
        "/api/v1/categories",
        json={"name": "Base Category"},
        headers=headers,
    ).json()

    # Invalid category_id in path
    assert client.put("/api/v1/categories/0", json={"name": "New"}, headers=headers).status_code == 422
    assert client.put("/api/v1/categories/-1", json={"name": "New"}, headers=headers).status_code == 422
    assert client.put("/api/v1/categories/abc", json={"name": "New"}, headers=headers).status_code == 422

    # Invalid names in request body
    assert client.put(f"/api/v1/categories/{cat['id']}", json={"name": ""}, headers=headers).status_code == 422
    assert client.put(f"/api/v1/categories/{cat['id']}", json={"name": "   "}, headers=headers).status_code == 422
    assert client.put(f"/api/v1/categories/{cat['id']}", json={"name": "string"}, headers=headers).status_code == 422
    assert client.put(f"/api/v1/categories/{cat['id']}", json={"name": "1234"}, headers=headers).status_code == 422
    assert client.put(f"/api/v1/categories/{cat['id']}", json={"name": "jhjkh88800soaps"}, headers=headers).status_code == 422
    assert client.put(f"/api/v1/categories/{cat['id']}", json={"name": "@#$%^"}, headers=headers).status_code == 422

    # Invalid descriptions in request body
    assert client.put(f"/api/v1/categories/{cat['id']}", json={"description": ""}, headers=headers).status_code == 422
    assert client.put(f"/api/v1/categories/{cat['id']}", json={"description": "   "}, headers=headers).status_code == 422
    assert client.put(f"/api/v1/categories/{cat['id']}", json={"description": "string"}, headers=headers).status_code == 422

    # Non-existing category_id -> 404
    assert client.put("/api/v1/categories/999999", json={"name": "Valid Name"}, headers=headers).status_code == 404


def test_update_category_parent_validation(tenant_fixture):
    headers = tenant_fixture["headers"]
    cat = client.post(
        "/api/v1/categories",
        json={"name": "Self Category"},
        headers=headers,
    ).json()

    # Self-parenting: parent_id == category_id -> 422
    resp_self = client.put(
        f"/api/v1/categories/{cat['id']}",
        json={"parent_id": cat["id"]},
        headers=headers,
    )
    assert resp_self.status_code == 422, f"Expected 422 for self-parenting, got {resp_self.status_code}"

    # Non-existing parent -> 404
    resp_nonexistent = client.put(
        f"/api/v1/categories/{cat['id']}",
        json={"parent_id": 999999},
        headers=headers,
    )
    assert resp_nonexistent.status_code == 404


def test_update_category_cross_tenant(tenant_fixture):
    headers_a = tenant_fixture["headers"]

    slug_b = f"catb-{uuid.uuid4().hex[:8]}"
    email_b = f"owner-{slug_b}@example.com"
    client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Store {slug_b}",
            "slug": slug_b,
            "email": email_b,
            "admin_name": "Admin B",
            "password": "Password123!",
        },
    )
    login_b = client.post(
        "/api/v1/auth/login",
        json={"email": email_b, "password": "Password123!"},
    )
    headers_b = {"Authorization": f"Bearer {login_b.json()['access_token']}"}

    cat_b = client.post(
        "/api/v1/categories",
        json={"name": "Tenant B Cat"},
        headers=headers_b,
    ).json()

    # Tenant A attempts to update Tenant B's category -> 404
    resp_cross = client.put(
        f"/api/v1/categories/{cat_b['id']}",
        json={"name": "Hacked Category"},
        headers=headers_a,
    )
    assert resp_cross.status_code == 404


# =====================================================================
# 5. DELETE /api/v1/categories/{category_id}
# =====================================================================

def test_delete_category_valid(tenant_fixture):
    headers = tenant_fixture["headers"]
    cat = client.post(
        "/api/v1/categories",
        json={"name": "Category to Delete"},
        headers=headers,
    ).json()

    del_resp = client.delete(f"/api/v1/categories/{cat['id']}", headers=headers)
    assert del_resp.status_code == 200, del_resp.text
    body = del_resp.json()
    assert body["success"] is True
    assert body["message"] == "Category deleted successfully"
    assert body["data"]["id"] == cat["id"]

    # Verify category is gone
    get_resp = client.get(f"/api/v1/categories/{cat['id']}", headers=headers)
    assert get_resp.status_code == 404


def test_delete_category_validation(tenant_fixture):
    headers = tenant_fixture["headers"]

    # ID 0 -> 422
    assert client.delete("/api/v1/categories/0", headers=headers).status_code == 422

    # Negative ID -> 422
    assert client.delete("/api/v1/categories/-1", headers=headers).status_code == 422

    # Text ID -> 422
    assert client.delete("/api/v1/categories/abc", headers=headers).status_code == 422

    # Non-existing ID -> 404
    assert client.delete("/api/v1/categories/999999", headers=headers).status_code == 404


def test_delete_category_cross_tenant(tenant_fixture):
    headers_a = tenant_fixture["headers"]

    slug_b = f"catb-{uuid.uuid4().hex[:8]}"
    email_b = f"owner-{slug_b}@example.com"
    client.post(
        "/api/v1/auth/register",
        params={
            "tenant_name": f"Store {slug_b}",
            "slug": slug_b,
            "email": email_b,
            "admin_name": "Admin B",
            "password": "Password123!",
        },
    )
    login_b = client.post(
        "/api/v1/auth/login",
        json={"email": email_b, "password": "Password123!"},
    )
    headers_b = {"Authorization": f"Bearer {login_b.json()['access_token']}"}

    cat_b = client.post(
        "/api/v1/categories",
        json={"name": "Tenant B Delete Target"},
        headers=headers_b,
    ).json()

    # Tenant A attempts to delete Tenant B's category -> 404
    resp_cross = client.delete(f"/api/v1/categories/{cat_b['id']}", headers=headers_a)
    assert resp_cross.status_code == 404


def test_delete_category_conflict_products(tenant_fixture):
    headers = tenant_fixture["headers"]
    tenant_id = tenant_fixture["tenant_id"]

    cat = client.post(
        "/api/v1/categories",
        json={"name": "Category With Products"},
        headers=headers,
    ).json()

    # Associate a product with this category via database
    db = SessionLocal()
    prod = Product(
        tenant_id=tenant_id,
        category_id=cat["id"],
        name="Associated Product",
        sku=f"SKU-{uuid.uuid4().hex[:6]}",
        price=Decimal("49.99"),
        cost_price=Decimal("30.00"),
    )
    db.add(prod)
    db.commit()
    db.close()

    # Deletion should be blocked with 409 Conflict
    del_resp = client.delete(f"/api/v1/categories/{cat['id']}", headers=headers)
    assert del_resp.status_code == 409, f"Expected 409 Conflict, got {del_resp.status_code}: {del_resp.text}"


def test_delete_category_conflict_subcategories(tenant_fixture):
    headers = tenant_fixture["headers"]

    parent_cat = client.post(
        "/api/v1/categories",
        json={"name": "Parent Category Conflict"},
        headers=headers,
    ).json()

    # Create child subcategory
    child_cat = client.post(
        "/api/v1/categories",
        json={"name": "Child Subcategory", "parent_id": parent_cat["id"]},
        headers=headers,
    ).json()

    # Deleting parent should be blocked with 409 Conflict
    del_resp = client.delete(f"/api/v1/categories/{parent_cat['id']}", headers=headers)
    assert del_resp.status_code == 409, f"Expected 409 Conflict, got {del_resp.status_code}: {del_resp.text}"


def test_create_root_category_explicit_null_parent(tenant_fixture):
    headers = tenant_fixture["headers"]
    resp = client.post(
        "/api/v1/categories",
        json={"name": "Explicit Root Category", "parent_id": None},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["name"] == "Explicit Root Category"
    assert data["parent_id"] is None


def test_create_category_reject_script_injection(tenant_fixture):
    headers = tenant_fixture["headers"]
    resp1 = client.post(
        "/api/v1/categories",
        json={"name": "<script>alert(1)</script>"},
        headers=headers,
    )
    assert resp1.status_code == 422

    resp2 = client.post(
        "/api/v1/categories",
        json={"name": "Safe Name", "description": "javascript:void(0)"},
        headers=headers,
    )
    assert resp2.status_code == 422


def test_update_category_circular_hierarchy_rejected(tenant_fixture):
    headers = tenant_fixture["headers"]

    # Create root
    root = client.post(
        "/api/v1/categories",
        json={"name": "Root Hierarchy"},
        headers=headers,
    ).json()

    # Create child
    child = client.post(
        "/api/v1/categories",
        json={"name": "Child Hierarchy", "parent_id": root["id"]},
        headers=headers,
    ).json()

    # Create grandchild
    grandchild = client.post(
        "/api/v1/categories",
        json={"name": "Grandchild Hierarchy", "parent_id": child["id"]},
        headers=headers,
    ).json()

    # Attempt to set root's parent to grandchild -> 422 Circular Reference
    resp_cycle = client.put(
        f"/api/v1/categories/{root['id']}",
        json={"parent_id": grandchild["id"]},
        headers=headers,
    )
    assert resp_cycle.status_code == 422, f"Expected 422 for circular parenting, got {resp_cycle.status_code}"
    body = resp_cycle.json()
    assert "circular reference" in str(body).lower() or "detail" in body


def test_update_category_unset_parent_to_root(tenant_fixture):
    headers = tenant_fixture["headers"]

    root = client.post(
        "/api/v1/categories",
        json={"name": "Root Parent"},
        headers=headers,
    ).json()

    child = client.post(
        "/api/v1/categories",
        json={"name": "Child To Be Root", "parent_id": root["id"]},
        headers=headers,
    ).json()
    assert child["parent_id"] == root["id"]

    # Update child to unset parent_id back to null
    update_resp = client.put(
        f"/api/v1/categories/{child['id']}",
        json={"parent_id": None},
        headers=headers,
    )
    assert update_resp.status_code == 200, update_resp.text
    assert update_resp.json()["parent_id"] is None


def test_update_category_reject_null_name(tenant_fixture):
    headers = tenant_fixture["headers"]

    cat = client.post(
        "/api/v1/categories",
        json={"name": "Category For Null Name Test"},
        headers=headers,
    ).json()

    resp = client.put(
        f"/api/v1/categories/{cat['id']}",
        json={"name": None},
        headers=headers,
    )
    assert resp.status_code == 422


def test_create_category_invalid_json_specifies_expected_value(tenant_fixture):
    headers = tenant_fixture["headers"]
    invalid_body = '{"name": "nailpaint", "description": "bast quality", "parent_id": **}'
    resp = client.post(
        "/api/v1/categories",
        content=invalid_body,
        headers={"Content-Type": "application/json", **headers},
    )
    assert resp.status_code == 422
    data = resp.json()
    assert "parent_id" in str(data)
    assert "Expected an integer" in str(data)

def test_list_categories_descending_order_newest_first(tenant_fixture):
    headers = tenant_fixture["headers"]

    # Create categories sequentially
    cat1 = client.post("/api/v1/categories", json={"name": "Alpha Cat Order Test"}, headers=headers).json()
    cat2 = client.post("/api/v1/categories", json={"name": "Beta Cat Order Test"}, headers=headers).json()
    cat3 = client.post("/api/v1/categories", json={"name": "Gamma Cat Order Test"}, headers=headers).json()

    resp = client.get("/api/v1/categories", headers=headers)
    assert resp.status_code == 200
    data = resp.json()["data"]

    ids = [c["id"] for c in data if c["id"] in {cat1["id"], cat2["id"], cat3["id"]}]
    assert ids == [cat3["id"], cat2["id"], cat1["id"]], f"Expected newest first [cat3, cat2, cat1], got {ids}"


# =====================================================================
# 10. GET /api/v1/categories/export (Excel & CSV)
# =====================================================================

def test_export_categories_excel(tenant_fixture):
    headers = tenant_fixture["headers"]
    # Ensure at least one category exists
    client.post("/api/v1/categories", json={"name": "Export Test Category", "description": "Export testing"}, headers=headers)

    resp = client.get("/api/v1/categories/export?format=excel&is_active=all", headers=headers)
    assert resp.status_code == 200
    assert "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" in resp.headers["content-type"]
    assert "attachment; filename=categories_export_" in resp.headers["content-disposition"]
    assert resp.headers["content-disposition"].endswith(".xlsx")
    assert len(resp.content) > 0


def test_export_categories_csv(tenant_fixture):
    headers = tenant_fixture["headers"]
    client.post("/api/v1/categories", json={"name": "Export CSV Category", "description": "CSV testing"}, headers=headers)

    resp = client.get("/api/v1/categories/export?format=csv&is_active=all", headers=headers)
    assert resp.status_code == 200
    assert "text/csv" in resp.headers["content-type"]
    assert "attachment; filename=categories_export_" in resp.headers["content-disposition"]
    assert resp.headers["content-disposition"].endswith(".csv")
    csv_text = resp.content.decode("utf-8")
    assert "Category ID,Category Name,Parent Category,Status,Total Products,Description,Created Date" in csv_text
    assert "Export CSV Category" in csv_text


def test_export_categories_filter_active(tenant_fixture):
    headers = tenant_fixture["headers"]
    resp = client.get("/api/v1/categories/export?format=csv&is_active=true", headers=headers)
    assert resp.status_code == 200
    csv_text = resp.content.decode("utf-8")
    assert "Category Name" in csv_text

    resp_all = client.get("/api/v1/categories/export?format=csv&is_active=all", headers=headers)
    assert resp_all.status_code == 200

    resp_inactive = client.get("/api/v1/categories/export?format=csv&is_active=false", headers=headers)
    assert resp_inactive.status_code == 200


def test_export_categories_invalid_format(tenant_fixture):
    headers = tenant_fixture["headers"]
    # Required format missing
    assert client.get("/api/v1/categories/export?is_active=all", headers=headers).status_code == 422

    # Required is_active missing
    assert client.get("/api/v1/categories/export?format=csv", headers=headers).status_code == 422

    # Random / invalid / placeholder format values strictly rejected with 422
    for bad_format in ["123", "!@#$", "nausomd", "----", "string", "null", "", "   ", "undefined"]:
        resp = client.get(f"/api/v1/categories/export?format={bad_format}&is_active=all", headers=headers)
        assert resp.status_code == 422, f"Expected 422 for bad format '{bad_format}', got {resp.status_code}"


def test_export_categories_search_validation(tenant_fixture):
    headers = tenant_fixture["headers"]
    # Invalid search keywords rejected with 422
    for bad_search in ["string", "null", "none", "----", "---", "--", "@#$%^", "!@#$%"]:
        resp = client.get(f"/api/v1/categories/export?format=csv&is_active=all&search={bad_search}", headers=headers)
        assert resp.status_code == 422, f"Expected 422 for bad search '{bad_search}', got {resp.status_code}"

    # Valid search accepted
    resp_valid = client.get("/api/v1/categories/export?format=csv&is_active=all&search=Export", headers=headers)
    assert resp_valid.status_code == 200


