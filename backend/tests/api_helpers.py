"""HTTP helpers shared by API tests. All data is SAMPLE data on the reserved .test domain."""

from fastapi.testclient import TestClient

from tests.helpers import TEST_DOMAIN, TEST_OTP

Headers = dict[str, str]


def register(client: TestClient, label: str, **overrides: str) -> dict:
    body = {
        "shop_name": f"Sample Seeds {label.upper()}",
        "owner_name": f"Sample Owner {label.upper()}",
        "owner_login": f"owner-{label}@{TEST_DOMAIN}",
        "branch_town": "Sample Town",
        **overrides,
    }
    response = client.post("/api/shops/register", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def login(client: TestClient, login_id: str) -> Headers:
    assert client.post("/api/auth/otp/request", json={"login": login_id}).status_code == 202
    response = client.post("/api/auth/otp/verify", json={"login": login_id, "code": TEST_OTP})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def add_staff(client: TestClient, headers: Headers, who: str, role: str, branch_id: str):
    return client.post(
        "/api/staff",
        headers=headers,
        json={
            "display_name": f"Sample {who}",
            "login": f"{who}@{TEST_DOMAIN}",
            "role": role,
            "branch_id": branch_id,
        },
    )
