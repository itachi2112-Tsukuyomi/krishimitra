"""Products, sales, udhaar repayments and the udhaar list — through the HTTP API.

All prices are SAMPLE values for tests, not market prices.
"""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.money import today_ist
from tests.api_helpers import Headers, add_staff, login, register
from tests.helpers import TEST_DOMAIN


@pytest.fixture
def shop(client: TestClient) -> dict:
    """Shop A with: owner, a counter staff member, a second branch, a product and a customer."""
    info = register(client, "a")
    owner = login(client, f"owner-a@{TEST_DOMAIN}")
    add_staff(client, owner, "counter", "staff", info["branch_id"])
    second = client.post("/api/branches", headers=owner, json={"name": "Second"}).json()
    add_staff(client, owner, "mgr2", "manager", second["id"])
    product = client.post(
        "/api/products",
        headers=owner,
        json={"name": "Sample DAP", "category": "fertilizer", "unit": "bag",
              "unit_weight_kg": "50", "default_unit_price": "1400.00"},
    ).json()  # fmt: skip
    customer = client.post(
        "/api/customers", headers=owner, json={"display_name": "Sample Farmer Ramesh"}
    ).json()
    return {
        **info,
        "owner": owner,
        "staff": login(client, f"counter@{TEST_DOMAIN}"),
        "manager2": login(client, f"mgr2@{TEST_DOMAIN}"),
        "second_branch_id": second["id"],
        "product_id": product["id"],
        "customer_id": customer["id"],
    }


def sell(client: TestClient, headers: Headers, shop: dict, **fields):
    body = {"customer_id": shop["customer_id"], "product_id": shop["product_id"], **fields}
    return client.post("/api/sales", headers=headers, json=body)


def udhaar(client: TestClient, headers: Headers) -> dict[str, str]:
    return {
        u["customer_name"]: u["balance"] for u in client.get("/api/udhaar", headers=headers).json()
    }


# ---------------------------------------------------------------- products


def test_products_are_managed_by_owner_and_managers(client: TestClient, shop: dict) -> None:
    body = {"name": "Sample Urea", "category": "fertilizer", "unit": "bag"}
    assert client.post("/api/products", headers=shop["staff"], json=body).status_code == 403
    assert client.post("/api/products", headers=shop["manager2"], json=body).status_code == 201
    assert client.post("/api/products", headers=shop["owner"], json=body).status_code == 409

    names = [p["name"] for p in client.get("/api/products", headers=shop["staff"]).json()]
    assert names == ["Sample DAP", "Sample Urea"]

    patched = client.patch(
        f"/api/products/{shop['product_id']}",
        headers=shop["owner"],
        json={"default_unit_price": "1450.00", "is_active": False},
    )
    assert patched.json()["default_unit_price"] == "1450.00"
    assert [p["name"] for p in client.get("/api/products", headers=shop["staff"]).json()] == [
        "Sample Urea"
    ]


# ---------------------------------------------------------------- sales and udhaar


def test_credit_sale_becomes_udhaar(client: TestClient, shop: dict) -> None:
    response = sell(client, shop["staff"], shop, quantity="2", paid_amount="0")
    assert response.status_code == 201
    sale = response.json()
    assert (sale["unit_price"], sale["amount"], sale["paid_amount"], sale["credit_amount"]) == (
        "1400.00",
        "2800.00",
        "0.00",
        "2800.00",
    )
    assert (sale["product_name"], sale["sold_on"]) == ("Sample DAP", today_ist().isoformat())
    assert udhaar(client, shop["owner"]) == {"Sample Farmer Ramesh": "2800.00"}


def test_partial_payment_repayment_and_advance(client: TestClient, shop: dict) -> None:
    sell(client, shop["staff"], shop, quantity="2", unit_price="1350.50", paid_amount="1000")
    assert udhaar(client, shop["owner"]) == {"Sample Farmer Ramesh": "1701.00"}  # 2701 - 1000

    pay = {"customer_id": shop["customer_id"], "amount": "701"}
    payment = client.post("/api/payments", headers=shop["staff"], json=pay).json()
    assert udhaar(client, shop["owner"]) == {"Sample Farmer Ramesh": "1000.00"}

    client.post("/api/payments", headers=shop["staff"], json={**pay, "amount": "1200"})
    assert udhaar(client, shop["owner"]) == {"Sample Farmer Ramesh": "-200.00"}  # advance

    reversed_ = client.post(
        f"/api/payments/{payment['id']}/reverse",
        headers=shop["owner"],
        json={"reason": "Sample: cheque bounced"},
    )
    assert reversed_.json()["amount"] == "-701.00"
    assert udhaar(client, shop["owner"]) == {"Sample Farmer Ramesh": "501.00"}


@pytest.mark.parametrize(
    ("fields", "status_code"),
    [
        ({"quantity": "2", "paid_amount": "2800.01"}, 422),  # paid more than the bill
        ({"quantity": "0", "paid_amount": "0"}, 422),
        ({"quantity": "1.0001", "paid_amount": "0"}, 422),  # more than 3 decimal places
        ({"quantity": "1", "unit_price": "10.005", "paid_amount": "0"}, 422),
        ({"quantity": "1", "paid_amount": "0",
          "sold_on": (today_ist() + timedelta(days=1)).isoformat()}, 422),
        ({"quantity": "1", "paid_amount": "-1"}, 422),
    ],
)  # fmt: skip
def test_bad_sales_are_rejected(
    client: TestClient, shop: dict, fields: dict, status_code: int
) -> None:
    assert sell(client, shop["staff"], shop, **fields).status_code == status_code


def test_product_without_a_price_needs_one(client: TestClient, shop: dict) -> None:
    seed = client.post(
        "/api/products",
        headers=shop["owner"],
        json={"name": "Sample Seed", "category": "seed", "unit": "packet"},
    ).json()
    body = {"customer_id": shop["customer_id"], "product_id": seed["id"], "quantity": "1",
            "paid_amount": "0"}  # fmt: skip
    assert client.post("/api/sales", headers=shop["staff"], json=body).status_code == 422
    body["unit_price"] = "850"
    assert client.post("/api/sales", headers=shop["staff"], json=body).json()["amount"] == "850.00"


def test_branch_rules_for_recording(client: TestClient, shop: dict) -> None:
    other = shop["second_branch_id"]
    assert sell(client, shop["staff"], shop, quantity="1", paid_amount="0",
                branch_id=other).status_code == 403  # fmt: skip
    assert sell(client, shop["owner"], shop, quantity="1", paid_amount="0").status_code == 422
    by_owner = sell(client, shop["owner"], shop, quantity="1", paid_amount="0", branch_id=other)
    assert by_owner.status_code == 201

    # Branch-scoped views: the second branch's manager sees only that sale and its udhaar.
    assert len(client.get("/api/sales", headers=shop["manager2"]).json()) == 1
    assert len(client.get("/api/sales", headers=shop["staff"]).json()) == 0
    assert udhaar(client, shop["manager2"]) == {"Sample Farmer Ramesh": "1400.00"}
    assert udhaar(client, shop["staff"]) == {}


def test_reversing_a_sale(client: TestClient, shop: dict) -> None:
    sale = sell(client, shop["staff"], shop, quantity="2", paid_amount="0").json()
    url = f"/api/sales/{sale['id']}/reverse"
    reason = {"reason": "Sample: wrong customer"}

    assert client.post(url, headers=shop["staff"], json=reason).status_code == 403
    assert client.post(url, headers=shop["owner"], json={"reason": "x"}).status_code == 422
    reversal = client.post(url, headers=shop["owner"], json=reason)
    assert reversal.status_code == 201
    body = reversal.json()
    assert (body["quantity"], body["amount"], body["reverses_id"], body["reason"]) == (
        "-2.000",
        "-2800.00",
        sale["id"],
        "Sample: wrong customer",
    )
    assert udhaar(client, shop["owner"]) == {}
    assert client.post(url, headers=shop["owner"], json=reason).status_code == 409
    again = client.post(f"/api/sales/{body['id']}/reverse", headers=shop["owner"], json=reason)
    assert again.status_code == 409


# ---------------------------------------------------------------- isolation


def test_other_shops_see_and_touch_nothing(client: TestClient, shop: dict) -> None:
    sale = sell(client, shop["staff"], shop, quantity="2", paid_amount="0").json()
    register(client, "b")
    owner_b = login(client, f"owner-b@{TEST_DOMAIN}")

    assert client.get("/api/sales", headers=owner_b).json() == []
    assert client.get("/api/udhaar", headers=owner_b).json() == []
    assert client.get("/api/products", headers=owner_b).json() == []
    reverse = client.post(
        f"/api/sales/{sale['id']}/reverse", headers=owner_b, json={"reason": "Sample attack"}
    )
    assert reverse.status_code == 404
    b_branch = client.get("/api/branches", headers=owner_b).json()[0]["id"]
    steal = sell(client, owner_b, shop, quantity="1", paid_amount="0", branch_id=b_branch)
    assert steal.status_code == 422  # A's customer and product are invisible to B
    assert udhaar(client, shop["owner"]) == {"Sample Farmer Ramesh": "2800.00"}
