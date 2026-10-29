"""The farmer operations the WhatsApp bot will call, end to end against Postgres."""

from decimal import Decimal

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from app import farmers
from app.db import apply_context
from tests.factories import SAMPLE_PHONES, SeededShop


def test_onboarding_path(app_engine: Engine, two_shops: tuple[SeededShop, SeededShop]) -> None:
    a, _ = two_shops
    factory = sessionmaker(app_engine)
    ref = farmers.find_or_create_farmer(app_engine, SAMPLE_PHONES[0])
    assert ref.created and ref.language is None

    with farmers.farmer_session(factory, ref.id) as db:
        farmers.set_language(db, "mr")
        farmers.accept_privacy_notice(db)
        farmers.set_profile(db, name="  Sample Farmer  ", village="Sample Village")
        joined = farmers.join_shop(db, "TESTA1")
        assert joined is not None and joined.shop_name == "Sample Shop A"
        assert farmers.grant_shop_consent(db, joined.shop_id, "purchase_link", "wamid.SAMPLE")
        assert not farmers.grant_shop_consent(db, joined.shop_id, "purchase_link")  # idempotent
        farmers.start_season(db, crop="सोयाबीन", season="kharif", year=2026, area=20, unit="guntha")

    with farmers.farmer_session(factory, ref.id) as db:
        profile = farmers.get_profile(db)
        seasons = farmers.list_seasons(db)
        access = farmers.list_shop_access(db)
    assert profile == farmers.FarmerProfile("Sample Farmer", "Sample Village", "mr", True)
    assert [(s.crop, s.area_acres) for s in seasons] == [("सोयाबीन", Decimal("0.500"))]
    assert [(x.shop_name, x.scope) for x in access] == [("Sample Shop A", "purchase_link")]
    assert farmers.find_or_create_farmer(app_engine, SAMPLE_PHONES[0]).language == "mr"
    assert a.shop_id == joined.shop_id


def test_revoking_without_scope_revokes_everything_for_that_shop(
    app_engine: Engine, two_shops: tuple[SeededShop, SeededShop]
) -> None:
    factory = sessionmaker(app_engine)
    ref = farmers.find_or_create_farmer(app_engine, SAMPLE_PHONES[1])
    with farmers.farmer_session(factory, ref.id) as db:
        farmers.accept_privacy_notice(db)
        shop = farmers.join_shop(db, "TESTA1")
        assert shop is not None
        farmers.grant_shop_consent(db, shop.shop_id, "purchase_link")
        farmers.grant_shop_consent(db, shop.shop_id, "season_summary")
        assert farmers.revoke_shop_consent(db, shop.shop_id) == 2
        assert farmers.list_shop_access(db) == []
        assert farmers.revoke_shop_consent(db, shop.shop_id) == 0


def test_withdrawing_privacy_consent_stops_everything(
    app_engine: Engine, two_shops: tuple[SeededShop, SeededShop]
) -> None:
    factory = sessionmaker(app_engine)
    ref = farmers.find_or_create_farmer(app_engine, SAMPLE_PHONES[2])
    with farmers.farmer_session(factory, ref.id) as db:
        farmers.accept_privacy_notice(db)
        shop = farmers.join_shop(db, "TESTA1")
        assert shop is not None
        farmers.grant_shop_consent(db, shop.shop_id, "season_summary")
        farmers.withdraw_privacy_consent(db)
        assert farmers.list_shop_access(db) == []
        assert not farmers.get_profile(db).privacy_accepted

    with pytest.raises(ProgrammingError):
        with farmers.farmer_session(factory, ref.id) as db:
            farmers.start_season(db, crop="Wheat", season="rabi", year=2026)
    with pytest.raises(ProgrammingError, match="privacy notice not accepted"):
        with farmers.farmer_session(factory, ref.id) as db:
            farmers.join_shop(db, "TESTB1")


def test_closing_a_season(app_engine: Engine, two_shops: tuple[SeededShop, SeededShop]) -> None:
    factory = sessionmaker(app_engine)
    ref = farmers.find_or_create_farmer(app_engine, SAMPLE_PHONES[3])
    with farmers.farmer_session(factory, ref.id) as db:
        farmers.accept_privacy_notice(db)
        farm = farmers.add_farm(db, name="Sample Farm")
        plot = farmers.add_plot(db, farm_id=farm, area="1.5", name="Sample Plot")
        season = farmers.start_season(db, crop="Tur", season="kharif", year=2026, plot_id=plot)
        assert farmers.close_season(db, season)
        assert not farmers.close_season(db, season)
        assert farmers.list_seasons(db) == []
        assert [s.status for s in farmers.list_seasons(db, active_only=False)] == ["closed"]


def test_shop_owner_sees_consent_events_but_not_private_ones(
    app_engine: Engine, migrator_engine: Engine, two_shops: tuple[SeededShop, SeededShop]
) -> None:
    a, _ = two_shops
    factory = sessionmaker(app_engine)
    ref = farmers.find_or_create_farmer(app_engine, SAMPLE_PHONES[4])
    with farmers.farmer_session(factory, ref.id) as db:
        farmers.accept_privacy_notice(db)
        farmers.join_shop(db, "TESTA1")
        farmers.grant_shop_consent(db, a.shop_id, "season_summary")
        farmers.revoke_shop_consent(db, a.shop_id)

    with migrator_engine.connect() as conn:
        all_actions = (
            conn.execute(
                text("SELECT action FROM audit_log WHERE actor_type = 'farmer' ORDER BY id")
            )
            .scalars()
            .all()
        )
    assert all_actions == [
        "farmer.privacy_accepted",
        "farmer.joined_shop",
        "consent.granted",
        "consent.revoked",
    ]

    with app_engine.begin() as conn:
        apply_context(conn, a.owner)
        seen_by_shop = (
            conn.execute(
                text("SELECT action FROM audit_log WHERE actor_type = 'farmer' ORDER BY id")
            )
            .scalars()
            .all()
        )
    assert seen_by_shop == ["farmer.joined_shop", "consent.granted", "consent.revoked"]
