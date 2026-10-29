"""Liveness and readiness checks.

/health/live  — the process is up (no dependencies touched).
/health/ready — database reachable as km_app, schema at the latest migration, Redis reachable.
Responses never include error text: exception messages can contain hostnames or credentials.
"""

import logging
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

log = logging.getLogger(__name__)
router = APIRouter(prefix="/health", tags=["health"])

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def expected_migration_heads() -> set[str]:
    return set(ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_heads())


def check_database(engine: Engine) -> tuple[str, str]:
    """Returns (database_status, migrations_status)."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            try:
                current = set(
                    conn.execute(text("SELECT version_num FROM alembic_version")).scalars()
                )
            except SQLAlchemyError:
                # No version table (or no grant on it yet) means the schema was never migrated.
                return "ok", "pending"
    except SQLAlchemyError:
        log.warning("readiness: database check failed")
        return "fail", "unknown"
    return "ok", ("ok" if current == expected_migration_heads() else "pending")


def check_redis(client: Redis) -> str:
    try:
        client.ping()
    except RedisError:
        log.warning("readiness: redis check failed")
        return "fail"
    return "ok"


@router.get("/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
def ready(request: Request) -> JSONResponse:
    database, migrations = check_database(request.app.state.engine)
    checks = {
        "database": database,
        "migrations": migrations,
        "redis": check_redis(request.app.state.redis),
    }
    healthy = all(v == "ok" for v in checks.values())
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "ok" if healthy else "unavailable", "checks": checks},
    )
