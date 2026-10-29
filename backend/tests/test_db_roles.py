"""The runtime role must not be able to escape row-level security or change the schema."""

import psycopg
import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError, ProgrammingError

from app.config import Settings
from app.db import make_engine

ROLE_FLAGS = text(
    "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb"
    " FROM pg_roles WHERE rolname = current_user"
)


def test_app_role_has_no_dangerous_attributes(app_engine: Engine) -> None:
    with app_engine.connect() as conn:
        assert tuple(conn.execute(ROLE_FLAGS).one()) == (False, False, False, False)


def test_migrator_role_is_not_superuser_and_cannot_bypass_rls(migrator_engine: Engine) -> None:
    with migrator_engine.connect() as conn:
        rolsuper, rolbypassrls, *_ = conn.execute(ROLE_FLAGS).one()
    assert (rolsuper, rolbypassrls) == (False, False)


@pytest.mark.parametrize(
    "statement",
    ["CREATE TABLE intruder (id int)", "CREATE TEMP TABLE intruder (id int)"],
)
def test_app_role_cannot_create_tables(app_engine: Engine, statement: str) -> None:
    with pytest.raises(ProgrammingError) as excinfo, app_engine.begin() as conn:
        conn.execute(text(statement))
    assert isinstance(excinfo.value.orig, psycopg.errors.InsufficientPrivilege)


def test_app_role_cannot_connect_to_maintenance_database(settings: Settings) -> None:
    engine = make_engine(settings.model_copy(update={"postgres_db": "postgres"}).database_url)
    try:
        with pytest.raises(OperationalError, match="permission denied"):
            engine.connect()
    finally:
        engine.dispose()
