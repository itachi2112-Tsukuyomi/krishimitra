"""Shared fixtures. Tests use the separate krishimitra_test database and Redis DB 15.

Run inside Docker:  docker compose run --rm api pytest
"""

from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy import Engine, text

from app import auth
from app.config import Settings, get_settings
from app.db import make_engine
from app.health import ALEMBIC_INI
from app.main import create_app
from tests.factories import SeededShop, seed_shop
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
