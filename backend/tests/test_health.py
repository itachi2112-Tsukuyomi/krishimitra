import pytest
from fastapi.testclient import TestClient

from app import health
from app.config import Settings
from app.main import create_app
from tests.helpers import redis_url_with


def get(settings: Settings, path: str):
    with TestClient(create_app(settings)) as client:
        return client.get(path)


def test_live_needs_no_dependencies(settings: Settings) -> None:
    broken = settings.model_copy(update={"postgres_port": 1, "redis_url": "redis://nowhere:1/0"})
    response = get(broken, "/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_when_everything_is_up(settings: Settings, migrated: None) -> None:
    response = get(settings, "/health/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"database": "ok", "migrations": "ok", "redis": "ok"},
    }


def test_ready_reports_database_down_without_leaking_details(
    settings: Settings, migrated: None
) -> None:
    broken = settings.model_copy(update={"postgres_port": 1})
    response = get(broken, "/health/ready")
    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "fail", "migrations": "unknown", "redis": "ok"}
    assert settings.km_app_password.get_secret_value() not in response.text
    assert settings.postgres_host not in response.text


def test_ready_reports_redis_down(settings: Settings, migrated: None) -> None:
    broken = settings.model_copy(update={"redis_url": redis_url_with(settings.redis_url, port=1)})
    response = get(broken, "/health/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["redis"] == "fail"


def test_ready_reports_pending_migrations(
    settings: Settings, migrated: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulates new code deployed before `alembic upgrade head` ran.
    monkeypatch.setattr(health, "expected_migration_heads", lambda: {"9999"})
    response = get(settings, "/health/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["migrations"] == "pending"
