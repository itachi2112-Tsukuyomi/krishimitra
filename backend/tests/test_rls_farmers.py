"""Farmer-owned data, shop links and consent — enforced by Postgres, tested as km_app."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import Engine, Row, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import sessionmaker

from app import farmers
from app.db import RequestContext, apply_context
from tests.factories import SAMPLE_PHONES, SeededShop, farmer_ctx, seed_farmer
from tests.helpers import is_privilege_error, is_rls_violation


def run(engine: Engine, ctx: RequestContext | None, sql: str, **params: object) -> list[Row]:
    with engine.begin() as conn:
        if ctx is not None:
            apply_context(conn, ctx)
        result = conn.execute(text(sql), params)
        return result.all() if result.returns_rows else []


def column(engine: Engine, ctx: RequestContext | None, sql: str, **params: object) -> set:
    return {row[0] for row in run(engine, ctx, sql, **params)}


@dataclass(frozen=True)
class World:
    """SAMPLE data: shops A and B; farmer 1 joined A; farmer 2 joined A and B."""

    a: SeededShop
    b: SeededShop
    f1: UUID
    f2: UUID
    f1_season: UUID
    f2_season: UUID


@pytest.fixture
def world(app_engine: Engine, two_shops: tuple[SeededShop, SeededShop]) -> World:
    a, b = two_shops
    factory = sessionmaker(app_engine)
    f1 = seed_farmer(app_engine, SAMPLE_PHONES[0], name="Sample Farmer One")
    f2 = seed_farmer(app_engine, SAMPLE_PHONES[1], name="Sample Farmer Two")
    with farmers.farmer_session(factory, f1) as db:
        farmers.join_shop(db, "TESTA1")
        s1 = farmers.start_season(db, crop="Soybean", season="kharif", year=2026, area="3")
    with farmers.farmer_session(factory, f2) as db:
        farmers.join_shop(db, "TESTA1")
        farmers.join_shop(db, "TESTB1")
        s2 = farmers.start_season(
            db, crop="Cotton", season="kharif", year=2026, area=40, unit="guntha"
        )
    return World(a, b, f1, f2, s1, s2)


def grant(engine: Engine, farmer_id: UUID, shop_id: UUID, scope: str) -> None:
    with farmers.farmer_session(sessionmaker(engine), farmer_id) as db:
        farmers.grant_shop_consent(db, shop_id, scope)  # type: ignore[arg-type]


def revoke(engine: Engine, farmer_id: UUID, shop_id: UUID) -> None:
    with farmers.farmer_session(sessionmaker(engine), farmer_id) as db:
        farmers.revoke_shop_consent(db, shop_id)


# ---------------------------------------------------------------- identity


def test_farmer_lookup_by_phone_is_idempotent(app_engine: Engine, clean_db: None) -> None:
    first = farmers.find_or_create_farmer(app_engine, "+91 60000 00001")
    second = farmers.find_or_create_farmer(app_engine, "6000000001")
    assert (first.created, second.created) == (True, False)
    assert first.id == second.id


def test_database_rejects_malformed_phone_numbers(app_engine: Engine, clean_db: None) -> None:
    with pytest.raises(IntegrityError):
        run(app_engine, None, "SELECT * FROM farmer_find_or_create('12345')")


def test_farmer_cannot_change_their_phone_number(app_engine: Engine, world: World) -> None:
    with pytest.raises(ProgrammingError) as excinfo:
        run(app_engine, farmer_ctx(world.f1), "UPDATE farmers SET phone_e164 = '+916000000099'")
    assert is_privilege_error(excinfo.value)


# ---------------------------------------------------------------- isolation


def test_each_farmer_sees_only_their_own_rows(app_engine: Engine, world: World) -> None:
    f1 = farmer_ctx(world.f1)
    assert column(app_engine, f1, "SELECT id FROM farmers") == {world.f1}
    assert column(app_engine, f1, "SELECT id FROM crop_seasons") == {world.f1_season}
    assert column(app_engine, f1, "SELECT farmer_id FROM shop_customers") == {world.f1}
    assert column(app_engine, f1, "SELECT name FROM shops") == {"Sample Shop A"}

    f2 = farmer_ctx(world.f2)
    assert column(app_engine, f2, "SELECT name FROM shops") == {"Sample Shop A", "Sample Shop B"}


@pytest.mark.parametrize("role", ["owner", "manager", "staff"])
def test_shops_never_read_the_farmers_table(app_engine: Engine, world: World, role: str) -> None:
    ctx = getattr(world.a, role)
    assert run(app_engine, ctx, "SELECT id FROM farmers") == []


def test_shop_sees_its_own_customer_links_only(app_engine: Engine, world: World) -> None:
    a_customers = column(app_engine, world.a.staff, "SELECT farmer_id FROM shop_customers")
    b_customers = column(app_engine, world.b.owner, "SELECT farmer_id FROM shop_customers")
    assert a_customers == {world.f1, world.f2}  # staff see customers: they record sales
    assert b_customers == {world.f2}


# ---------------------------------------------------------------- privacy notice first


def test_nothing_is_recorded_before_the_privacy_notice_is_accepted(
    app_engine: Engine, world: World
) -> None:
    f3 = seed_farmer(app_engine, SAMPLE_PHONES[2], accept_privacy=False)
    ctx = farmer_ctx(f3)
    for sql in [
        "INSERT INTO farms (farmer_id, name) VALUES (app_farmer_id(), 'X')",
        "INSERT INTO crop_seasons (farmer_id, crop, season, year)"
        " VALUES (app_farmer_id(), 'Soybean', 'kharif', 2026)",
    ]:
        with pytest.raises(ProgrammingError) as excinfo:
            run(app_engine, ctx, sql)
        assert is_rls_violation(excinfo.value)

    with pytest.raises(ProgrammingError, match="privacy notice not accepted"):
        run(app_engine, ctx, "SELECT * FROM farmer_join_shop('TESTA1')")


# ---------------------------------------------------------------- joining shops


def test_join_reuses_the_shops_walk_in_entry(app_engine: Engine, world: World) -> None:
    walk_in = run(
        app_engine,
        world.a.staff,
        "INSERT INTO shop_customers (shop_id, display_name, phone_e164)"
        " VALUES (:shop, 'Sample Walk-in', :phone) RETURNING id",
        shop=world.a.shop_id,
        phone=SAMPLE_PHONES[3],
    )[0][0]
    f4 = seed_farmer(app_engine, SAMPLE_PHONES[3])
    with farmers.farmer_session(sessionmaker(app_engine), f4) as db:
        joined = farmers.join_shop(db, "testa1")  # codes are case-insensitive
        again = farmers.join_shop(db, "TESTA1")
        unknown = farmers.join_shop(db, "NOPE99")

    assert joined is not None and joined.customer_id == walk_in and joined.newly_linked
    assert again is not None and not again.newly_linked
    assert unknown is None
    rows = run(
        app_engine,
        world.a.owner,
        "SELECT count(*) FROM shop_customers WHERE phone_e164 = :p",
        p=SAMPLE_PHONES[3],
    )
    assert rows[0][0] == 1


def test_suspended_shop_cannot_be_joined(
    app_engine: Engine, migrator_engine: Engine, world: World
) -> None:
    run(
        migrator_engine,
        None,
        "UPDATE shops SET status = 'suspended' WHERE id = :id",
        id=world.b.shop_id,
    )
    with farmers.farmer_session(sessionmaker(app_engine), world.f1) as db:
        assert farmers.join_shop(db, "TESTB1") is None


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE shop_customers SET farmer_id = :f",
        "INSERT INTO shop_customers (shop_id, farmer_id, display_name)"
        " VALUES (app_shop_id(), :f, 'Sample')",
    ],
    ids=["relink", "insert-linked"],
)
def test_shops_cannot_link_themselves_to_a_farmer(
    app_engine: Engine, world: World, sql: str
) -> None:
    with pytest.raises(ProgrammingError) as excinfo:
        run(app_engine, world.b.owner, sql, f=world.f1)
    assert is_privilege_error(excinfo.value)


# ---------------------------------------------------------------- consent


def test_shops_cannot_grant_consent_to_themselves(app_engine: Engine, world: World) -> None:
    with pytest.raises(ProgrammingError) as excinfo:
        run(
            app_engine,
            world.a.owner,
            "INSERT INTO farmer_shop_consents (farmer_id, shop_id, scope)"
            " VALUES (:f, app_shop_id(), 'season_summary')",
            f=world.f1,
        )
    assert is_rls_violation(excinfo.value)


def test_farmer_can_consent_only_to_shops_they_joined(app_engine: Engine, world: World) -> None:
    with pytest.raises(ProgrammingError) as excinfo:
        grant(app_engine, world.f1, world.b.shop_id, "season_summary")
    assert is_rls_violation(excinfo.value)


def test_seasons_are_visible_only_with_active_season_summary_consent(
    app_engine: Engine, world: World
) -> None:
    a, b = world.a, world.b

    def a_owner_sees() -> set[UUID]:
        return column(app_engine, a.owner, "SELECT id FROM crop_seasons")

    assert a_owner_sees() == set()

    grant(app_engine, world.f1, a.shop_id, "purchase_link")
    assert a_owner_sees() == set(), "purchase_link must not reveal farm records"

    grant(app_engine, world.f1, a.shop_id, "season_summary")
    assert a_owner_sees() == {world.f1_season}  # not farmer 2's season
    assert column(app_engine, a.manager, "SELECT id FROM crop_seasons") == {world.f1_season}
    assert column(app_engine, a.staff, "SELECT id FROM crop_seasons") == set()
    assert column(app_engine, b.owner, "SELECT id FROM crop_seasons") == set()

    revoke(app_engine, world.f1, a.shop_id)
    assert a_owner_sees() == set()


def test_revocation_is_final_and_uses_server_time(app_engine: Engine, world: World) -> None:
    f1 = farmer_ctx(world.f1)
    grant(app_engine, world.f1, world.a.shop_id, "season_summary")
    run(app_engine, f1, "UPDATE farmer_shop_consents SET revoked_at = '2000-01-01'")
    [(granted_at, revoked_at)] = run(
        app_engine, f1, "SELECT granted_at, revoked_at FROM farmer_shop_consents"
    )
    assert revoked_at >= granted_at > datetime(2026, 1, 1, tzinfo=UTC)

    with pytest.raises(IntegrityError, match="revocation is final"):
        run(app_engine, f1, "UPDATE farmer_shop_consents SET revoked_at = NULL")

    grant(app_engine, world.f1, world.a.shop_id, "season_summary")
    assert len(run(app_engine, f1, "SELECT id FROM farmer_shop_consents")) == 2  # history kept


def test_privacy_consent_time_cannot_be_backdated(app_engine: Engine, world: World) -> None:
    f1 = farmer_ctx(world.f1)
    run(app_engine, f1, "UPDATE farmers SET privacy_consented_at = '2000-01-01'")
    [(consented_at,)] = run(app_engine, f1, "SELECT privacy_consented_at FROM farmers")
    assert datetime.now(UTC) - consented_at < timedelta(minutes=5)


# ---------------------------------------------------------------- integrity


@pytest.mark.parametrize(
    "table",
    ["farmers", "shop_customers", "farmer_shop_consents", "farms", "plots", "crop_seasons"],
)
def test_nobody_can_delete_farmer_data(app_engine: Engine, world: World, table: str) -> None:
    for ctx in (farmer_ctx(world.f1), world.a.owner):
        with pytest.raises(ProgrammingError) as excinfo:
            run(app_engine, ctx, f"DELETE FROM {table}")  # noqa: S608
        assert is_privilege_error(excinfo.value)


def test_season_cannot_use_another_farmers_plot(app_engine: Engine, world: World) -> None:
    factory = sessionmaker(app_engine)
    with farmers.farmer_session(factory, world.f2) as db:
        f2_plot = farmers.add_plot(db, area="1", name="Sample plot")
    with pytest.raises(IntegrityError, match="crop_seasons_plot_same_farmer"):
        with farmers.farmer_session(factory, world.f1) as db:
            farmers.start_season(db, crop="Wheat", season="rabi", year=2026, plot_id=f2_plot)


def test_same_crop_season_twice_is_rejected(app_engine: Engine, world: World) -> None:
    with pytest.raises(IntegrityError, match="crop_seasons_unique_key"):
        with farmers.farmer_session(sessionmaker(app_engine), world.f1) as db:
            farmers.start_season(db, crop="  SOYBEAN ", season="kharif", year=2026)
