"""Every migration must downgrade and re-apply cleanly. Leaves the test DB at head."""

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text

FUNCTION_EXISTS = text("SELECT to_regprocedure('app_shop_id()') IS NOT NULL")


def test_downgrade_to_base_and_upgrade_to_head(
    alembic_cfg: Config, migrator_engine: Engine
) -> None:
    command.downgrade(alembic_cfg, "base")
    with migrator_engine.connect() as conn:
        assert conn.execute(FUNCTION_EXISTS).scalar_one() is False

    command.upgrade(alembic_cfg, "head")
    with migrator_engine.connect() as conn:
        assert conn.execute(FUNCTION_EXISTS).scalar_one() is True
