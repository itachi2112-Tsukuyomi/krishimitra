"""Shop registration, MOCK OTP login, branches and staff — through the HTTP API."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.config import Settings
from app.main import create_app
from tests.api_helpers import add_staff, login, register
from tests.helpers import TEST_DOMAIN, TEST_OTP

# ---------------------------------------------------------------- registration and login


def test_register_login_and_me(client: TestClient) -> None:
    shop = register(client, "a")
    assert re.fullmatch(r"SAMP\d{2}", shop["join_code"])

    me = client.get("/api/me", headers=login(client, f"owner-a@{TEST_DOMAIN}")).json()
    assert me["role"] == "owner"
    assert me["shop_id"] == shop["shop_id"]
    assert me["shop_name"] == "Sample Seeds A"
    assert me["branch_id"] is None


def test_non_latin_shop_name_still_gets_a_join_code(client: TestClient) -> None:
    shop = register(client, "m", shop_name="शिवम सीड्स (नमुना)")
    assert re.fullmatch(r"[A-Z]{4}\d{2}", shop["join_code"])


def test_phone_login_is_normalised(client: TestClient) -> None:
    register(client, "p", owner_login="+91 0000 000001")  # fake number; nothing is ever sent
    assert client.get("/api/me", headers=login(client, "+910000000001")).status_code == 200


def test_duplicate_owner_login_is_rejected(client: TestClient) -> None:
    register(client, "a")
    response = client.post(
        "/api/shops/register",
        json={
            "shop_name": "Sample Other",
            "owner_name": "X",
            "owner_login": f"owner-a@{TEST_DOMAIN}",
        },
    )
    assert response.status_code == 409


@pytest.mark.parametrize("bad_login", ["not-an-email", "12345", "+0123456789", ""])
def test_invalid_logins_are_rejected(client: TestClient, bad_login: str) -> None:
    response = client.post(
        "/api/shops/register",
        json={"shop_name": "Sample Shop", "owner_name": "X", "owner_login": bad_login},
    )
    assert response.status_code == 422


def test_unknown_login_gets_the_same_answer_but_cannot_log_in(client: TestClient) -> None:
    register(client, "a")
    known = client.post("/api/auth/otp/request", json={"login": f"owner-a@{TEST_DOMAIN}"})
    unknown = client.post("/api/auth/otp/request", json={"login": f"ghost@{TEST_DOMAIN}"})
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())
    verify = client.post(
        "/api/auth/otp/verify", json={"login": f"ghost@{TEST_DOMAIN}", "code": TEST_OTP}
    )
    assert verify.status_code == 401


def test_five_wrong_codes_burn_the_otp(client: TestClient) -> None:
    register(client, "a")
    owner = f"owner-a@{TEST_DOMAIN}"
    client.post("/api/auth/otp/request", json={"login": owner})
    for _ in range(5):
        wrong = client.post("/api/auth/otp/verify", json={"login": owner, "code": "000000"})
        assert wrong.status_code == 401
    right = client.post("/api/auth/otp/verify", json={"login": owner, "code": TEST_OTP})
    assert right.status_code == 401


def test_otp_is_single_use(client: TestClient) -> None:
    register(client, "a")
    owner = f"owner-a@{TEST_DOMAIN}"
    login(client, owner)
    again = client.post("/api/auth/otp/verify", json={"login": owner, "code": TEST_OTP})
    assert again.status_code == 401


def test_otp_requests_are_rate_limited(client: TestClient) -> None:
    register(client, "a")
    codes = [
        client.post("/api/auth/otp/request", json={"login": f"owner-a@{TEST_DOMAIN}"}).status_code
        for _ in range(4)
    ]
    assert codes == [202, 202, 202, 429]


@pytest.mark.parametrize("path", ["/api/me", "/api/branches", "/api/staff"])
def test_endpoints_need_a_valid_session(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer made-up"}).status_code == 401


def test_logout_ends_the_session(client: TestClient) -> None:
    register(client, "a")
    headers = login(client, f"owner-a@{TEST_DOMAIN}")
    assert client.post("/api/auth/logout", headers=headers).status_code == 204
    assert client.get("/api/me", headers=headers).status_code == 401


def test_production_refuses_to_start_with_mock_login(settings: Settings) -> None:
    with pytest.raises(RuntimeError, match="mock"):
        create_app(settings.model_copy(update={"app_env": "prod"}))


# ---------------------------------------------------------------- roles


def test_owner_builds_a_team_and_each_role_is_limited(client: TestClient) -> None:
    shop = register(client, "a")
    owner = login(client, f"owner-a@{TEST_DOMAIN}")
    main = shop["branch_id"]

    second = client.post("/api/branches", headers=owner, json={"name": "Second", "town": "Sample"})
    assert second.status_code == 201
    second_id = second.json()["id"]
    assert client.post("/api/branches", headers=owner, json={"name": "Second"}).status_code == 409

    assert add_staff(client, owner, "mgr", "manager", main).status_code == 201
    far_staff = add_staff(client, owner, "far", "staff", second_id)
    assert far_staff.status_code == 201

    manager = login(client, f"mgr@{TEST_DOMAIN}")
    assert [b["id"] for b in client.get("/api/branches", headers=manager).json()] == [main]
    assert client.post("/api/branches", headers=manager, json={"name": "X"}).status_code == 403
    near_staff = add_staff(client, manager, "near", "staff", main)
    assert near_staff.status_code == 201
    assert add_staff(client, manager, "x1", "staff", second_id).status_code == 403
    assert add_staff(client, manager, "x2", "manager", main).status_code == 403

    near_id = near_staff.json()["id"]
    far_id = far_staff.json()["id"]
    assert (
        client.patch(f"/api/staff/{far_id}", headers=manager, json={"is_active": False}).status_code
        == 404
    )
    assert (
        client.patch(f"/api/staff/{near_id}", headers=manager, json={"role": "manager"}).status_code
        == 403
    )
    deactivated = client.patch(f"/api/staff/{near_id}", headers=manager, json={"is_active": False})
    assert deactivated.status_code == 200
    assert deactivated.json()["is_active"] is False

    visible_to_manager = {u["login"] for u in client.get("/api/staff", headers=manager).json()}
    assert visible_to_manager == {f"mgr@{TEST_DOMAIN}", f"near@{TEST_DOMAIN}"}

    staff = login(client, f"far@{TEST_DOMAIN}")
    assert [u["id"] for u in client.get("/api/staff", headers=staff).json()] == [far_id]
    assert add_staff(client, staff, "x3", "staff", second_id).status_code == 403

    me = client.get("/api/me", headers=owner).json()
    assert (
        client.patch(
            f"/api/staff/{me['user_id']}", headers=owner, json={"is_active": False}
        ).status_code
        == 400
    )


def test_deactivated_user_loses_access_immediately(client: TestClient) -> None:
    shop = register(client, "a")
    owner = login(client, f"owner-a@{TEST_DOMAIN}")
    staff_id = add_staff(client, owner, "worker", "staff", shop["branch_id"]).json()["id"]
    staff = login(client, f"worker@{TEST_DOMAIN}")
    assert client.get("/api/me", headers=staff).status_code == 200

    client.patch(f"/api/staff/{staff_id}", headers=owner, json={"is_active": False})
    assert client.get("/api/me", headers=staff).status_code == 401


# ---------------------------------------------------------------- isolation between shops


def test_shops_cannot_see_or_touch_each_other(client: TestClient) -> None:
    shop_a = register(client, "a")
    register(client, "b")
    owner_a = login(client, f"owner-a@{TEST_DOMAIN}")
    owner_b = login(client, f"owner-b@{TEST_DOMAIN}")
    a_staff_id = add_staff(client, owner_a, "astaff", "staff", shop_a["branch_id"]).json()["id"]

    b_branches = client.get("/api/branches", headers=owner_b).json()
    b_staff = client.get("/api/staff", headers=owner_b).json()
    assert shop_a["branch_id"] not in {b["id"] for b in b_branches}
    assert [u["login"] for u in b_staff] == [f"owner-b@{TEST_DOMAIN}"]

    hijack = client.patch(f"/api/staff/{a_staff_id}", headers=owner_b, json={"is_active": False})
    assert hijack.status_code == 404
    plant = add_staff(client, owner_b, "spy", "staff", shop_a["branch_id"])
    assert plant.status_code == 422


def test_audit_trail_records_team_changes_without_personal_data(
    client: TestClient, migrator_engine: Engine
) -> None:
    shop = register(client, "a")
    owner = login(client, f"owner-a@{TEST_DOMAIN}")
    client.post("/api/branches", headers=owner, json={"name": "Second"})
    add_staff(client, owner, "auditee", "staff", shop["branch_id"])

    with migrator_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT action, meta::text AS meta FROM audit_log ORDER BY id")
        ).all()
    assert [r.action for r in rows] == ["shop.registered", "branch.created", "shop_user.created"]
    assert not any("@" in r.meta or "Sample" in r.meta for r in rows)
