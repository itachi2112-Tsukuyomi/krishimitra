"""Shared fixtures. Tests use the separate krishimitra_test database and Redis DB 15.

Run inside Docker:  docker compose run --rm api pytest
"""

from collections.abc import Iterator
from dataclasses import dataclass
from functools import partial
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy import Engine, text
from sqlalchemy.orm import sessionmaker

from app import auth, farmers
from app.config import Settings, get_settings
from app.db import make_engine
from app.health import ALEMBIC_INI
from app.main import create_app
from tests.factories import (
    SAMPLE_PHONES,
    SeededShop,
    add_product,
    record_sale,
    seed_farmer,
    seed_shop,
)
from tests.helpers import TEST_OTP, redis_url_with


@pytest.fixture(scope="session")
def settings() -> Settings:
    base = get_settings()
    return base.model_copy(
        update={
            "app_env": "test",
            "postgres_db": "krishimitra_test",
            "redis_url": redis_url_with(base.redis_url, db=15),
        }
    )


@pytest.fixture(scope="session")
def alembic_cfg(settings: Settings) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["database_url"] = settings.migrations_database_url
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
def migrated(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "head")


@pytest.fixture(scope="session")
def app_engine(settings: Settings, migrated: None) -> Iterator[Engine]:
    """Connects as km_app — the same role the API and worker use."""
    engine = make_engine(settings.database_url)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def migrator_engine(settings: Settings, migrated: None) -> Iterator[Engine]:
    engine = make_engine(settings.migrations_database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def clean_db(migrator_engine: Engine) -> None:
    """Empty every data table (as the owner, which bypasses RLS)."""
    with migrator_engine.begin() as conn:
        tables = conn.execute(
            text(
                "SELECT format('%I', tablename) FROM pg_tables"
                " WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            )
        ).scalars()
        # Names come from the catalogue, already quoted by format('%I').
        conn.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY"))  # noqa: S608


@pytest.fixture
def two_shops(app_engine: Engine, clean_db: None) -> tuple[SeededShop, SeededShop]:
    return seed_shop(app_engine, "a"), seed_shop(app_engine, "b")


@dataclass(frozen=True)
class Market:
    """SAMPLE world: farmer 1 joined shops A and B but allows purchase messages only from A;
    farmer 2 joined A. Prices are made up for tests, not market prices."""

    a: SeededShop
    b: SeededShop
    f1: UUID
    f2: UUID
    f1_season: UUID
    f2_season: UUID
    f1_at_a: UUID  # shop A's customer record for farmer 1
    f1_at_b: UUID
    f2_at_a: UUID
    dap: UUID  # shop A product, 1400.00 per bag
    urea: UUID  # shop B product, 300.00 per bag
    a_sale_f1: UUID  # 2 bags DAP, 2800.00, full credit
    b_sale_f1: UUID  # 1 bag urea, 300.00, paid
    a_sale_f2: UUID  # 1 bag DAP, 1400.00, paid


@pytest.fixture
def market(app_engine: Engine, two_shops: tuple[SeededShop, SeededShop]) -> Market:
    a, b = two_shops
    factory = sessionmaker(app_engine)
    f1 = seed_farmer(app_engine, SAMPLE_PHONES[10], name="Sample Farmer One")
    f2 = seed_farmer(app_engine, SAMPLE_PHONES[11], name="Sample Farmer Two")
    with farmers.farmer_session(factory, f1) as db:
        f1_at_a = farmers.join_shop(db, "TESTA1").customer_id  # type: ignore[union-attr]
        f1_at_b = farmers.join_shop(db, "TESTB1").customer_id  # type: ignore[union-attr]
        farmers.grant_shop_consent(db, a.shop_id, "purchase_link")
        s1 = farmers.start_season(db, crop="Soybean", season="kharif", year=2026, area="3")
    with farmers.farmer_session(factory, f2) as db:
        f2_at_a = farmers.join_shop(db, "TESTA1").customer_id  # type: ignore[union-attr]
        farmers.grant_shop_consent(db, a.shop_id, "purchase_link")
        s2 = farmers.start_season(db, crop="Cotton", season="kharif", year=2026, area="2")

    dap = add_product(app_engine, a.owner, "Sample DAP", price="1400.00")
    urea = add_product(app_engine, b.owner, "Sample Urea", price="300.00")
    sale = partial(record_sale, app_engine)
    return Market(
        a=a,
        b=b,
        f1=f1,
        f2=f2,
        f1_season=s1,
        f2_season=s2,
        f1_at_a=f1_at_a,
        f1_at_b=f1_at_b,
        f2_at_a=f2_at_a,
        dap=dap,
        urea=urea,
        a_sale_f1=sale(a.staff, branch_id=a.main_branch_id, customer_id=f1_at_a,
                       product_id=dap, qty="2", price="1400.00", paid="0"),
        b_sale_f1=sale(b.staff, branch_id=b.main_branch_id, customer_id=f1_at_b,
                       product_id=urea, qty="1", price="300.00", paid="300.00"),
        a_sale_f2=sale(a.staff, branch_id=a.main_branch_id, customer_id=f2_at_a,
                       product_id=dap, qty="1", price="1400.00", paid="1400.00"),
    )  # fmt: skip


@pytest.fixture
def redis_db(settings: Settings) -> Iterator[Redis]:
    client = Redis.from_url(settings.redis_url, decode_responses=True)  # test DB 15 only
    client.flushdb()
    yield client
    client.close()


@pytest.fixture
def client(
    settings: Settings, clean_db: None, redis_db: Redis, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setattr(auth, "generate_otp", lambda: TEST_OTP)
    with TestClient(create_app(settings)) as test_client:
        yield test_client
