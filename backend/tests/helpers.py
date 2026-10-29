from urllib.parse import urlsplit

import psycopg
from sqlalchemy.exc import DBAPIError

# All test logins use the reserved .test domain: clearly fake, never deliverable.
TEST_DOMAIN = "example.test"
TEST_OTP = "123456"


def redis_url_with(url: str, *, port: int | None = None, db: int | None = None) -> str:
    parts = urlsplit(url)
    netloc = parts.netloc if port is None else f"{parts.hostname}:{port}"
    path = parts.path if db is None else f"/{db}"
    return parts._replace(netloc=netloc, path=path).geturl()


def is_rls_violation(exc: DBAPIError) -> bool:
    return isinstance(exc.orig, psycopg.errors.InsufficientPrivilege) and (
        "row-level security" in str(exc.orig)
    )


def is_privilege_error(exc: DBAPIError) -> bool:
    return isinstance(exc.orig, psycopg.errors.InsufficientPrivilege)
