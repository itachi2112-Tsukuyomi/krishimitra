"""Shop staff login: MOCK one-time password (prototype only) and opaque session tokens.

MOCK_OTP: the code is written to the server log, not sent by SMS or email. Replace
request_otp() with a real SMS/email provider before any real shop uses this; the app refuses
to start with APP_ENV=prod while login is mocked.

Sessions are random tokens stored (as SHA-256 digests) in Redis rather than JWTs, so logout,
deactivation and role changes take effect on the very next request.
"""

import hashlib
import hmac
import logging
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, BaseModel, StringConstraints
from redis import Redis
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from app.db import RequestContext, ShopRole, session_scope

log = logging.getLogger(__name__)

OTP_TTL_SECONDS = 300
OTP_MAX_ATTEMPTS = 5
OTP_REQUESTS_PER_WINDOW = 3
OTP_REQUEST_WINDOW_SECONDS = 600
SESSION_TTL_SECONDS = 12 * 3600

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_PHONE = re.compile(r"\+[1-9][0-9]{7,14}")


def normalize_login(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("+"):
        value = value.replace(" ", "").replace("-", "")
    if not (_EMAIL.fullmatch(value) or _PHONE.fullmatch(value)):
        raise ValueError("login must be an email address or a phone number like +919876543210")
    return value


Login = Annotated[str, StringConstraints(max_length=254), AfterValidator(normalize_login)]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def generate_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


class TooManyRequestsError(Exception):
    pass


def request_otp(redis: Redis, engine: Engine, login: str) -> None:
    """Behaves the same whether or not the login exists, so it can't be used to find accounts."""
    rate_key = f"otp-rate:{_digest(login)}"
    if redis.incr(rate_key) == 1:
        redis.expire(rate_key, OTP_REQUEST_WINDOW_SECONDS)
    if int(redis.get(rate_key) or 0) > OTP_REQUESTS_PER_WINDOW:
        raise TooManyRequestsError

    with engine.begin() as conn:
        user_id = conn.execute(
            text("SELECT auth_find_shop_user(:login)"), {"login": login}
        ).scalar_one()
    if user_id is None:
        return

    code = generate_otp()
    key = f"otp:{_digest(login)}"
    redis.delete(key)
    redis.hset(key, mapping={"code": _digest(code), "user_id": str(user_id), "attempts": 0})
    redis.expire(key, OTP_TTL_SECONDS)
    log.warning("MOCK_OTP (not sent anywhere) shop_user=%s code=%s", user_id, code)


def verify_otp(redis: Redis, login: str, code: str) -> UUID | None:
    key = f"otp:{_digest(login)}"
    stored = redis.hgetall(key)
    if not stored:
        return None
    if redis.hincrby(key, "attempts", 1) > OTP_MAX_ATTEMPTS:
        redis.delete(key)
        return None
    if not hmac.compare_digest(stored["code"], _digest(code)):
        return None
    # Single use: only the request that actually deletes the key wins a race.
    if redis.delete(key) != 1:
        return None
    return UUID(stored["user_id"])


def create_session(redis: Redis, user_id: UUID) -> str:
    token = secrets.token_urlsafe(32)
    redis.set(f"session:{_digest(token)}", str(user_id), ex=SESSION_TTL_SECONDS)
    return token


def session_user(redis: Redis, token: str) -> UUID | None:
    user_id = redis.get(f"session:{_digest(token)}")
    return UUID(user_id) if user_id else None


def end_session(redis: Redis, token: str) -> None:
    redis.delete(f"session:{_digest(token)}")


# ---------------------------------------------------------------- request principal


@dataclass(frozen=True)
class ShopPrincipal:
    user_id: UUID
    shop_id: UUID
    branch_id: UUID | None
    role: ShopRole

    @property
    def context(self) -> RequestContext:
        return RequestContext(
            actor="shop_user",
            shop_id=self.shop_id,
            branch_id=self.branch_id,
            shop_role=self.role,
            shop_user_id=self.user_id,
        )


bearer = HTTPBearer(auto_error=False)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def current_shop_user(request: Request, credentials: Credentials) -> ShopPrincipal:
    """Role and branch are re-read from the database on every request, never trusted from the
    client, so a deactivated or re-assigned user is affected immediately."""
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise unauthorized
    redis: Redis = request.app.state.redis
    user_id = session_user(redis, credentials.credentials)
    if user_id is None:
        raise unauthorized
    with request.app.state.engine.begin() as conn:
        row = conn.execute(
            text("SELECT shop_id, branch_id, role FROM auth_load_shop_user(:id)"),
            {"id": user_id},
        ).one_or_none()
    if row is None:
        end_session(redis, credentials.credentials)
        raise unauthorized
    return ShopPrincipal(
        user_id=user_id, shop_id=row.shop_id, branch_id=row.branch_id, role=row.role
    )


CurrentShopUser = Annotated[ShopPrincipal, Depends(current_shop_user)]


def require_role(principal: ShopPrincipal, *roles: ShopRole) -> None:
    if principal.role not in roles:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "your role cannot do this")


@contextmanager
def shop_session(request: Request, principal: ShopPrincipal) -> Iterator[Session]:
    """A transaction whose RLS context is this shop user."""
    with session_scope(request.app.state.session_factory, principal.context) as session:
        yield session


# ---------------------------------------------------------------- endpoints

router = APIRouter(prefix="/api/auth", tags=["auth"])


class OtpRequest(BaseModel):
    login: Login


class OtpVerify(BaseModel):
    login: Login
    code: Annotated[str, StringConstraints(pattern=r"^\d{6}$")]


class SessionOut(BaseModel):
    token: str
    token_type: str = "bearer"  # noqa: S105 — the OAuth token type name, not a secret
    expires_in: int


@router.post("/otp/request", status_code=status.HTTP_202_ACCEPTED)
def otp_request(body: OtpRequest, request: Request) -> dict[str, object]:
    try:
        request_otp(request.app.state.redis, request.app.state.engine, body.login)
    except TooManyRequestsError:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "too many code requests; try again later"
        ) from None
    return {"status": "sent_if_account_exists", "mock": True}


@router.post("/otp/verify")
def otp_verify(body: OtpVerify, request: Request) -> SessionOut:
    user_id = verify_otp(request.app.state.redis, body.login, body.code)
    if user_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired code")
    token = create_session(request.app.state.redis, user_id)
    return SessionOut(token=token, expires_in=SESSION_TTL_SECONDS)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(request: Request, credentials: Credentials) -> None:
    if credentials is not None:
        end_session(request.app.state.redis, credentials.credentials)
