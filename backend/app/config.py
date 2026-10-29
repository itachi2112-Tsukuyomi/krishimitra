"""Settings come only from environment variables (Compose loads them from .env)."""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    app_env: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"

    postgres_host: str = "postgres"
    postgres_port: int = 5432
    postgres_db: str = "krishimitra"
    km_app_password: SecretStr
    km_migrator_password: SecretStr

    redis_url: str = "redis://redis:6379/0"

    def _pg_url(self, user: str, password: SecretStr) -> str:
        return (
            f"postgresql+psycopg://{user}:{password.get_secret_value()}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def database_url(self) -> str:
        """Runtime connection: km_app, always subject to row-level security."""
        return self._pg_url("km_app", self.km_app_password)

    @property
    def migrations_database_url(self) -> str:
        """Schema changes only: km_migrator, the table owner."""
        return self._pg_url("km_migrator", self.km_migrator_password)


@lru_cache
def get_settings() -> Settings:
    return Settings()
