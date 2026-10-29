"""Shop customers and consent-gated farm records, through the HTTP API."""

from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import sessionmaker

from app import farmers
from tests.api_helpers import add_staff, login, register
from tests.factories import SAMPLE_PHONES, seed_farmer
from tests.helpers import TEST_DOMAIN


def test_consent_controls_what_the_shop_sees(client: TestClient, app_engine: Engine) -> None:
    shop = register(client, "a")
    owner = login(client, f"owner-a@{TEST_DOMAIN}")
    add_staff(client, owner, "counter", "staff", shop["branch_id"])
    staff = login(client, f"counter@{TEST_DOMAIN}")

    farmer_id = seed_farmer(app_engine, SAMPLE_PHONES[0], name="Sample Farmer")
    factory = sessionmaker(app_engine)
    with farmers.farmer_session(factory, farmer_id) as db:
        farmers.join_shop(db, shop["join_code"])
        farmers.start_season(db, crop="Soybean", season="kharif", year=2026, area="3")

    [customer] = client.get("/api/customers", headers=owner).json()
    assert customer["display_name"] == "Sample Farmer"
    assert customer["phone"] == SAMPLE_PHONES[0]
    assert (customer["linked"], customer["purchase_link"], customer["season_summary"]) == (
        True,
        False,
        False,
    )
    seasons_url = f"/api/customers/{customer['id']}/seasons"
    assert client.get(seasons_url, headers=owner).status_code == 403

    with farmers.farmer_session(factory, farmer_id) as db:
        farmers.grant_shop_consent(db, shop["shop_id"], "season_summary")
    response = client.get(seasons_url, headers=owner)
    assert response.status_code == 200
    assert [(s["crop"], s["area_acres"]) for s in response.json()] == [("Soybean", "3.000")]
    assert client.get(seasons_url, headers=staff).status_code == 403  # staff never read farm data
    assert client.get("/api/customers", headers=staff).status_code == 200  # but see customers

    with farmers.farmer_session(factory, farmer_id) as db:
        farmers.revoke_shop_consent(db, shop["shop_id"])
    assert client.get(seasons_url, headers=owner).status_code == 403


def test_other_shops_get_not_found(client: TestClient, app_engine: Engine) -> None:
    shop_a = register(client, "a")
    register(client, "b")
    owner_b = login(client, f"owner-b@{TEST_DOMAIN}")

    farmer_id = seed_farmer(app_engine, SAMPLE_PHONES[1])
    with farmers.farmer_session(sessionmaker(app_engine), farmer_id) as db:
        farmers.join_shop(db, shop_a["join_code"])
        farmers.grant_shop_consent(db, shop_a["shop_id"], "season_summary")

    owner_a = login(client, f"owner-a@{TEST_DOMAIN}")
    [customer] = client.get("/api/customers", headers=owner_a).json()
    assert client.get("/api/customers", headers=owner_b).json() == []
    assert (
        client.get(f"/api/customers/{customer['id']}/seasons", headers=owner_b).status_code == 404
    )


def test_walk_in_customers(client: TestClient) -> None:
    shop = register(client, "a")
    owner = login(client, f"owner-a@{TEST_DOMAIN}")
    add_staff(client, owner, "counter", "staff", shop["branch_id"])
    staff = login(client, f"counter@{TEST_DOMAIN}")

    created = client.post(
        "/api/customers",
        headers=staff,
        json={"display_name": "Sample Walk-in", "phone": "060000 00009"},
    )
    assert created.status_code == 201
    assert created.json() == {
        "id": created.json()["id"],
        "display_name": "Sample Walk-in",
        "phone": "+916000000009",
        "linked": False,
        "purchase_link": False,
        "season_summary": False,
    }
    duplicate = client.post(
        "/api/customers", headers=owner, json={"display_name": "Again", "phone": "+916000000009"}
    )
    assert duplicate.status_code == 409
    no_phone = client.post("/api/customers", headers=owner, json={"display_name": "Sample Cash"})
    assert no_phone.status_code == 201
    bad_phone = client.post(
        "/api/customers", headers=owner, json={"display_name": "X", "phone": "12345"}
    )
    assert bad_phone.status_code == 422
