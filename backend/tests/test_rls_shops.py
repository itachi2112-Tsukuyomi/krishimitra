"""Row-level security for shops, branches, shop users and the audit log.

These tests talk to Postgres as km_app — the API's own role — and skip the Python role
checks entirely, so they prove the database alone keeps shops (and branches) apart.
"""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, Row, text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from app.db import RequestContext, apply_context
from tests.factories import SeededShop
from tests.helpers import is_privilege_error, is_rls_violation

TABLES = ["shops", "branches", "shop_users", "audit_log"]
Shops = tuple[SeededShop, SeededShop]


def run(engine: Engine, ctx: RequestContext | None, sql: str, **params: object) -> list[Row]:
    with engine.begin() as conn:
        if ctx is not None:
            apply_context(conn, ctx)
        result = conn.execute(text(sql), params)
        return result.all() if result.returns_rows else []


def ids(engine: Engine, ctx: RequestContext | None, table: str) -> set[UUID]:
    column = "shop_id" if table == "audit_log" else "id"
    return {row[0] for row in run(engine, ctx, f"SELECT {column} FROM {table}")}  # noqa: S608


def test_every_table_has_rls_enabled_and_a_policy(migrator_engine: Engine) -> None:
    """Guards future migrations: a new table without RLS fails this test."""
    with migrator_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT c.relname, c.relrowsecurity, count(p.polname) AS policies"
                " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " LEFT JOIN pg_policy p ON p.polrelid = c.oid"
                " WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname <> 'alembic_version'"
                " GROUP BY c.relname, c.relrowsecurity"
            )
        ).all()
    assert {r.relname for r in rows} >= set(TABLES)
    assert [r.relname for r in rows if not r.relrowsecurity or r.policies == 0] == []


@pytest.mark.parametrize(
    "ctx",
    [
        None,
        RequestContext(actor="farmer", farmer_id=uuid4()),
        RequestContext(actor="system"),
        RequestContext(actor="shop_user", shop_id=uuid4(), shop_role="owner", shop_user_id=uuid4()),
    ],
    ids=["no-context", "farmer", "system", "owner-of-unknown-shop"],
)
def test_without_a_matching_shop_context_nothing_is_visible(
    app_engine: Engine, two_shops: Shops, ctx: RequestContext | None
) -> None:
    for table in TABLES:
        assert ids(app_engine, ctx, table) == set(), table


def test_owner_sees_exactly_their_own_shop(app_engine: Engine, two_shops: Shops) -> None:
    a, _ = two_shops
    assert ids(app_engine, a.owner, "shops") == {a.shop_id}
    assert ids(app_engine, a.owner, "branches") == {a.main_branch_id, a.second_branch_id}
    assert ids(app_engine, a.owner, "shop_users") == {
        a.owner_id,
        a.manager_id,
        a.staff_id,
        a.second_staff_id,
    }
    assert ids(app_engine, a.owner, "audit_log") == {a.shop_id}


def test_manager_sees_only_their_branch(app_engine: Engine, two_shops: Shops) -> None:
    a, _ = two_shops
    assert ids(app_engine, a.manager, "shops") == {a.shop_id}
    assert ids(app_engine, a.manager, "branches") == {a.main_branch_id}
    assert ids(app_engine, a.manager, "shop_users") == {a.manager_id, a.staff_id}
    assert ids(app_engine, a.manager, "audit_log") == set()


def test_staff_see_only_themselves(app_engine: Engine, two_shops: Shops) -> None:
    a, _ = two_shops
    assert ids(app_engine, a.staff, "branches") == {a.main_branch_id}
    assert ids(app_engine, a.staff, "shop_users") == {a.staff_id}
    assert ids(app_engine, a.staff, "audit_log") == set()


def test_owner_cannot_create_a_branch_in_another_shop(app_engine: Engine, two_shops: Shops) -> None:
    a, b = two_shops
    with pytest.raises(ProgrammingError) as excinfo:
        run(
            app_engine,
            a.owner,
            "INSERT INTO branches (shop_id, name) VALUES (:s, 'X')",
            s=b.shop_id,
        )
    assert is_rls_violation(excinfo.value)


@pytest.mark.parametrize("role", ["manager", "staff"])
def test_only_owners_create_branches(app_engine: Engine, two_shops: Shops, role: str) -> None:
    a, _ = two_shops
    ctx = a.manager if role == "manager" else a.staff
    with pytest.raises(ProgrammingError) as excinfo:
        run(app_engine, ctx, "INSERT INTO branches (shop_id, name) VALUES (:s, 'X')", s=a.shop_id)
    assert is_rls_violation(excinfo.value)


def test_owner_cannot_rename_another_shop(app_engine: Engine, two_shops: Shops) -> None:
    a, b = two_shops
    run(app_engine, a.owner, "UPDATE shops SET name = 'Hacked' WHERE id = :id", id=b.shop_id)
    [(name,)] = run(app_engine, b.owner, "SELECT name FROM shops")
    assert name == "Sample Shop B"


def test_shop_status_is_not_writable_by_the_app(app_engine: Engine, two_shops: Shops) -> None:
    a, _ = two_shops
    with pytest.raises(ProgrammingError) as excinfo:
        run(app_engine, a.owner, "UPDATE shops SET status = 'suspended'")
    assert is_privilege_error(excinfo.value)


def test_manager_adds_staff_only_to_own_branch_and_cannot_promote(
    app_engine: Engine, two_shops: Shops
) -> None:
    a, _ = two_shops
    add = (
        "INSERT INTO shop_users (shop_id, branch_id, login, display_name, role)"
        " VALUES (:shop, :branch, :login, 'Sample New', :role)"
    )
    run(
        app_engine,
        a.manager,
        add,
        shop=a.shop_id,
        branch=a.main_branch_id,
        login="new1@example.test",
        role="staff",
    )

    def new_user(branch: UUID, login: str, role: str) -> dict[str, object]:
        return {"shop": a.shop_id, "branch": branch, "login": login, "role": role}

    forbidden = [
        ("other branch", add, new_user(a.second_branch_id, "new2@example.test", "staff")),
        ("add manager", add, new_user(a.main_branch_id, "new3@example.test", "manager")),
        ("promote", "UPDATE shop_users SET role = 'manager' WHERE id = :id", {"id": a.staff_id}),
        (
            "move",
            "UPDATE shop_users SET branch_id = :b WHERE id = :id",
            {"b": a.second_branch_id, "id": a.staff_id},
        ),
    ]
    for label, sql, params in forbidden:
        with pytest.raises(ProgrammingError) as excinfo:
            run(app_engine, a.manager, sql, **params)
        assert is_rls_violation(excinfo.value), label


def test_user_cannot_be_attached_to_another_shops_branch(
    app_engine: Engine, two_shops: Shops
) -> None:
    a, b = two_shops
    with pytest.raises(IntegrityError, match="shop_users_branch_same_shop"):
        run(
            app_engine,
            a.owner,
            "INSERT INTO shop_users (shop_id, branch_id, login, display_name, role)"
            " VALUES (:shop, :branch, 'x@example.test', 'Sample X', 'staff')",
            shop=a.shop_id,
            branch=b.main_branch_id,
        )


def test_role_and_branch_must_agree(app_engine: Engine, two_shops: Shops) -> None:
    a, _ = two_shops
    with pytest.raises(IntegrityError, match="shop_users_branch_matches_role"):
        run(
            app_engine,
            a.owner,
            "INSERT INTO shop_users (shop_id, branch_id, login, display_name, role)"
            " VALUES (:shop, NULL, 'y@example.test', 'Sample Y', 'manager')",
            shop=a.shop_id,
        )


@pytest.mark.parametrize("table", TABLES)
def test_app_role_can_never_delete(app_engine: Engine, two_shops: Shops, table: str) -> None:
    a, _ = two_shops
    with pytest.raises(ProgrammingError) as excinfo:
        run(app_engine, a.owner, f"DELETE FROM {table}")  # noqa: S608
    assert is_privilege_error(excinfo.value)


def test_audit_log_is_append_only_and_cannot_be_forged(
    app_engine: Engine, two_shops: Shops
) -> None:
    a, b = two_shops
    with pytest.raises(ProgrammingError) as excinfo:
        run(app_engine, a.owner, "UPDATE audit_log SET action = 'nothing.happened'")
    assert is_privilege_error(excinfo.value)

    forge = (
        "INSERT INTO audit_log (actor_type, actor_id, shop_id, action, entity)"
        " VALUES ('shop_user', :actor, :shop, 'test', 'test')"
    )
    for actor, shop in [(a.manager_id, a.shop_id), (a.owner_id, b.shop_id)]:
        with pytest.raises(ProgrammingError) as excinfo:
            run(app_engine, a.owner, forge, actor=actor, shop=shop)
        assert is_rls_violation(excinfo.value)


def test_register_shop_is_all_or_nothing(
    app_engine: Engine, migrator_engine: Engine, two_shops: Shops
) -> None:
    a, _ = two_shops
    with pytest.raises(IntegrityError, match="shop_users_login_key"):
        run(
            app_engine,
            None,
            "SELECT * FROM register_shop('Sample Dup', 'DUP001', 'Main', NULL, 'Sample', :login)",
            login=a.login("owner"),
        )
    [(count,)] = run(migrator_engine, None, "SELECT count(*) FROM shops")
    assert count == 2


def test_login_lookup_finds_only_active_users_of_active_shops(
    app_engine: Engine, migrator_engine: Engine, two_shops: Shops
) -> None:
    a, b = two_shops

    def find(login: str) -> UUID | None:
        return run(app_engine, None, "SELECT auth_find_shop_user(:login)", login=login)[0][0]

    assert find(a.login("owner").upper()) == a.owner_id  # case-insensitive
    assert find("nobody@example.test") is None

    run(
        app_engine, a.owner, "UPDATE shop_users SET is_active = false WHERE id = :id", id=a.staff_id
    )
    assert find(a.login("staff")) is None

    run(migrator_engine, None, "UPDATE shops SET status = 'suspended' WHERE id = :id", id=b.shop_id)
    assert find(b.login("owner")) is None
    assert run(app_engine, None, "SELECT * FROM auth_load_shop_user(:id)", id=b.owner_id) == []
