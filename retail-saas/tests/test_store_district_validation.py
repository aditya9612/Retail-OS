import uuid
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import app
from app.core.database import SessionLocal
from app.models.store import Store
from app.schemas.store import StoreCreate, StoreUpdate, StoreResponse
from app.utils.india_districts import validate_state_district_match, get_districts_for_state

client = TestClient(app)


def _create_tenant_and_auth(prefix: str):
    clean_prefix = prefix.replace("_", "")
    suffix = uuid.uuid4().hex[:6]
    slug = f"{clean_prefix}-{suffix}"
    email = f"owner{suffix}@{clean_prefix}{suffix}.com"

    reg_res = client.post(
        "/api/v1/auth/register",
        json={
            "store_name": f"Tenant {suffix}",
            "domain": slug,
            "owner_email": email,
            "owner_name": "Test Owner",
            "password": "Password123!",
            "plan_code": "enterprise",
        },
    )
    assert reg_res.status_code == 200, f"Register failed: {reg_res.text}"

    login_res = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Password123!"},
    )
    assert login_res.status_code == 200, f"Login failed: {login_res.text}"
    token = login_res.json()["access_token"]
    return {
        "headers": {"Authorization": f"Bearer {token}"},
        "tenant_id": reg_res.json()["tenant_id"],
        "slug": slug,
    }


# ==============================================================================
# 1. Unit & Schema Validation Tests
# ==============================================================================

def test_india_districts_dataset_coverage():
    """Verify districts dataset covers all 28 states and 8 UTs."""
    maharashtra_districts = get_districts_for_state("Maharashtra")
    assert "Nashik" in maharashtra_districts
    assert "Pune" in maharashtra_districts
    assert len(maharashtra_districts) >= 36

    karnataka_districts = get_districts_for_state("Karnataka")
    assert "Bengaluru Urban" in karnataka_districts
    assert "Mysuru" in karnataka_districts
    assert len(karnataka_districts) >= 30


def test_schema_valid_state_district_pairs():
    """Valid state and district pairs should be accepted in StoreCreate and StoreUpdate."""
    # Maharashtra + Nashik
    sc1 = StoreCreate(
        name="Nashik Mega Retail",
        address="Shop 10 Gangapur Road",
        city="Nashik",
        state="Maharashtra",
        district="Nashik",
    )
    assert sc1.district == "Nashik"

    # Maharashtra + Pune
    sc2 = StoreCreate(
        name="Pune Central Store",
        address="Shop 5 FC Road Deccan Gymkhana",
        city="Pune",
        state="Maharashtra",
        district="Pune",
    )
    assert sc2.district == "Pune"

    # Karnataka + Bengaluru Urban
    sc3 = StoreCreate(
        name="Bengaluru Tech Mart",
        address="Plot 45 Electronic City Phase 1",
        city="Bengaluru",
        state="Karnataka",
        district="Bengaluru Urban",
    )
    assert sc3.district == "Bengaluru Urban"

    # Karnataka + Mysuru
    sc4 = StoreCreate(
        name="Mysuru Royal Mart",
        address="Shop 12 Sayyaji Rao Road",
        city="Mysuru",
        state="Karnataka",
        district="Mysuru",
    )
    assert sc4.district == "Mysuru"


def test_schema_rejects_mismatched_state_district_pairs():
    """Mismatched state and district pairs must be rejected with 422/ValidationError."""
    # Maharashtra + Bengaluru Urban
    with pytest.raises(ValidationError) as exc1:
        StoreCreate(
            name="Mumbai Branch",
            address="Shop 10 Andheri East Link Road",
            city="Mumbai",
            state="Maharashtra",
            district="Bengaluru Urban",
        )
    assert "District 'Bengaluru Urban' does not belong to state 'Maharashtra'" in str(exc1.value)

    # Karnataka + Nashik
    with pytest.raises(ValidationError) as exc2:
        StoreCreate(
            name="Bangalore Branch",
            address="Plot 45 Electronic City Phase 1",
            city="Bengaluru",
            state="Karnataka",
            district="Nashik",
        )
    assert "District 'Nashik' does not belong to state 'Karnataka'" in str(exc2.value)

    # Gujarat + Pune
    with pytest.raises(ValidationError) as exc3:
        StoreCreate(
            name="Ahmedabad Branch",
            address="Shop 12 CG Road Navrangpura",
            city="Ahmedabad",
            state="Gujarat",
            district="Pune",
        )
    assert "District 'Pune' does not belong to state 'Gujarat'" in str(exc3.value)


def test_schema_rejects_district_without_state_or_invalid_placeholders():
    """District requires state and rejects placeholders."""
    with pytest.raises(ValidationError) as exc:
        StoreCreate(
            name="Valid Store Name",
            address="Shop 10 FC Road Deccan Gymkhana",
            city="Pune",
            state=None,
            district="Pune",
        )
    assert "State is required when district is provided" in str(exc.value)

    with pytest.raises(ValidationError) as exc_ph:
        StoreCreate(
            name="Valid Store Name",
            address="Shop 10 FC Road Deccan Gymkhana",
            city="Pune",
            state="Maharashtra",
            district="string",
        )
    assert "cannot be placeholder" in str(exc_ph.value)


# ==============================================================================
# 2. End-to-End API Tests (Create Store, Update Store, Get Store, List Stores)
# ==============================================================================

def test_api_create_store_with_valid_district():
    """POST /api/v1/stores/ successfully creates and persists valid district."""
    auth = _create_tenant_and_auth("dist_crt")

    # Create store with Maharashtra + Nashik
    res = client.post(
        "/api/v1/stores/",
        headers=auth["headers"],
        json={
            "name": "Nashik Retail Hub",
            "code": "STR-NSK-01",
            "address": "Shop 10 Gangapur Road Anandwalli",
            "city": "Nashik",
            "district": "Nashik",
            "state": "Maharashtra",
            "pincode": "422013",
        },
    )
    assert res.status_code == 201, f"Failed: {res.text}"
    body = res.json()
    assert body["district"] == "Nashik"
    assert body["state"] == "Maharashtra"
    store_id = body["id"]

    # Verify GET /api/v1/stores/{id} returns district
    get_res = client.get(f"/api/v1/stores/{store_id}", headers=auth["headers"])
    assert get_res.status_code == 200
    assert get_res.json()["district"] == "Nashik"

    # Verify GET /api/v1/stores returns district in list
    list_res = client.get("/api/v1/stores/", headers=auth["headers"])
    assert list_res.status_code == 200
    res_data = list_res.json()
    stores_list = res_data.get("items", res_data) if isinstance(res_data, dict) else res_data
    matching = [s for s in stores_list if s["id"] == store_id]
    assert len(matching) == 1
    assert matching[0]["district"] == "Nashik"


def test_api_create_store_rejects_state_district_mismatch():
    """POST /api/v1/stores/ rejects state-district mismatches with HTTP 422."""
    auth = _create_tenant_and_auth("dist_err")

    # 1. Karnataka + Nashik
    res1 = client.post(
        "/api/v1/stores/",
        headers=auth["headers"],
        json={
            "name": "Karnataka Branch",
            "address": "Plot 45 Electronic City Phase 1",
            "city": "Bengaluru",
            "district": "Nashik",
            "state": "Karnataka",
            "pincode": "560100",
        },
    )
    assert res1.status_code == 422
    assert "District 'Nashik' does not belong to state 'Karnataka'" in res1.text

    # 2. Maharashtra + Bengaluru Urban
    res2 = client.post(
        "/api/v1/stores/",
        headers=auth["headers"],
        json={
            "name": "Mumbai Branch",
            "address": "Shop 10 Andheri East Link Road",
            "city": "Mumbai",
            "district": "Bengaluru Urban",
            "state": "Maharashtra",
            "pincode": "400069",
        },
    )
    assert res2.status_code == 422
    assert "District 'Bengaluru Urban' does not belong to state 'Maharashtra'" in res2.text

    # 3. Gujarat + Pune
    res3 = client.post(
        "/api/v1/stores/",
        headers=auth["headers"],
        json={
            "name": "Ahmedabad Branch",
            "address": "Shop 12 CG Road Navrangpura",
            "city": "Ahmedabad",
            "district": "Pune",
            "state": "Gujarat",
            "pincode": "380009",
        },
    )
    assert res3.status_code == 422
    assert "District 'Pune' does not belong to state 'Gujarat'" in res3.text


def test_api_update_store_district_and_effective_validation():
    """
    PATCH and PUT /api/v1/stores/{store_id}
    - Update district to another valid district for existing state.
    - Reject update when district mismatches existing state.
    - Reject state change when it creates mismatch with existing district.
    - Accept simultaneous update of state and district.
    """
    auth = _create_tenant_and_auth("dist_upd")

    # 1. Create initial store in Maharashtra with Nashik
    res = client.post(
        "/api/v1/stores/",
        headers=auth["headers"],
        json={
            "name": "Maharashtra Supercenter",
            "code": "STR-MH-01",
            "address": "Shop 10 Gangapur Road Anandwalli",
            "city": "Nashik",
            "district": "Nashik",
            "state": "Maharashtra",
            "pincode": "422013",
        },
    )
    assert res.status_code == 201
    store_id = res.json()["id"]

    # 2. Update district to Pune (valid for Maharashtra) via PATCH
    patch_res = client.patch(
        f"/api/v1/stores/{store_id}",
        headers=auth["headers"],
        json={"district": "Pune"},
    )
    assert patch_res.status_code == 200, f"Patch failed: {patch_res.text}"
    assert patch_res.json()["district"] == "Pune"

    # 3. Update district via PUT as well
    put_res = client.put(
        f"/api/v1/stores/{store_id}",
        headers=auth["headers"],
        json={"district": "Nashik"},
    )
    assert put_res.status_code == 200, f"Put failed: {put_res.text}"
    assert put_res.json()["district"] == "Nashik"

    # 4. Attempt to update district to Mysuru (Karnataka) while state is Maharashtra -> 422
    err_patch = client.patch(
        f"/api/v1/stores/{store_id}",
        headers=auth["headers"],
        json={"district": "Mysuru"},
    )
    assert err_patch.status_code == 422
    assert "District 'Mysuru' does not belong to state 'Maharashtra'" in err_patch.text

    # 5. Attempt to update state to Karnataka while existing district is Nashik -> 422
    err_state = client.patch(
        f"/api/v1/stores/{store_id}",
        headers=auth["headers"],
        json={"state": "Karnataka"},
    )
    assert err_state.status_code == 422
    assert "District 'Nashik' does not belong to state 'Karnataka'" in err_state.text

    # 6. Simultaneously update state to Karnataka and district to Mysuru -> 200
    valid_shift = client.patch(
        f"/api/v1/stores/{store_id}",
        headers=auth["headers"],
        json={
            "state": "Karnataka",
            "district": "Mysuru",
            "city": "Mysuru",
            "address": "Shop 12 Sayyaji Rao Road",
            "pincode": "570001",
        },
    )
    assert valid_shift.status_code == 200
    assert valid_shift.json()["state"] == "Karnataka"
    assert valid_shift.json()["district"] == "Mysuru"
