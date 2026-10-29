"""FastAPI application factory. Run with: uvicorn app.main:create_app --factory"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from redis import Redis
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from app import auth, customers, health, sales, shops
from app.config import Settings, get_settings
from app.db import make_engine

log = logging.getLogger(__name__)


async def database_refused(request: Request, exc: ProgrammingError) -> JSONResponse:
    """A row-level-security or privilege refusal that slipped past the Python role checks."""
    if isinstance(exc.orig, psycopg.errors.InsufficientPrivilege):
        log.warning("database refused %s %s (RLS/privilege)", request.method, request.url.path)
        return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": "forbidden"})
    log.error("database programming error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "internal error"})


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level)
    if settings.app_env == "prod":
        # Shop login is a MOCK OTP (code printed to the log). Never run that in production.
        raise RuntimeError("APP_ENV=prod is not allowed while shop login is mocked")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        app.state.engine = make_engine(settings.database_url)
        app.state.session_factory = sessionmaker(app.state.engine)
        app.state.redis = Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=2,
            socket_timeout=2,
            decode_responses=True,
        )
        yield
        app.state.redis.close()
        app.state.engine.dispose()

    app = FastAPI(
        title="KrishiMitra API",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )
    app.add_exception_handler(ProgrammingError, database_refused)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(shops.router)
    app.include_router(customers.router)
    app.include_router(sales.router)
    return app
