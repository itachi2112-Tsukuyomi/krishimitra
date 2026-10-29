"""Database engine and per-transaction request context for row-level security.

Every query runs inside a transaction that first sets app.actor, app.shop_id, ... with
set_config(..., is_local => true). Postgres clears transaction-local settings at COMMIT or
ROLLBACK, so a pooled connection can never carry one user's context into the next request.
RLS policies read these values through the app_*() SQL functions (migrations 0001, 0002).

Threat model: RLS here protects against application bugs (a missing WHERE shop_id = ...,
an id guessed from another shop). It does not protect against SQL injection — injected SQL
could call set_config itself — so every query must stay parameterised.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

Actor = Literal["shop_user", "farmer", "system"]
ShopRole = Literal["owner", "manager", "staff"]


@dataclass(frozen=True)
class RequestContext:
    actor: Actor
    shop_id: UUID | None = None
    branch_id: UUID | None = None
    shop_role: ShopRole | None = None
    shop_user_id: UUID | None = None
    farmer_id: UUID | None = None


_SET_CONTEXT = text(
    "SELECT set_config('app.actor', :actor, true),"
    " set_config('app.shop_id', :shop_id, true),"
    " set_config('app.branch_id', :branch_id, true),"
    " set_config('app.shop_role', :shop_role, true),"
    " set_config('app.shop_user_id', :shop_user_id, true),"
    " set_config('app.farmer_id', :farmer_id, true)"
)


def make_engine(url: str) -> Engine:
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        connect_args={"connect_timeout": 3},
    )


def apply_context(conn: Connection, ctx: RequestContext) -> None:
    """Set the RLS context for the current transaction only. Unset values become ''."""

    def s(value: object) -> str:
        return "" if value is None else str(value)

    conn.execute(
        _SET_CONTEXT,
        {
            "actor": ctx.actor,
            "shop_id": s(ctx.shop_id),
            "branch_id": s(ctx.branch_id),
            "shop_role": s(ctx.shop_role),
            "shop_user_id": s(ctx.shop_user_id),
            "farmer_id": s(ctx.farmer_id),
        },
    )


@contextmanager
def session_scope(factory: sessionmaker[Session], ctx: RequestContext) -> Iterator[Session]:
    """One transaction with the given context: commits on success, rolls back on error."""
    with factory.begin() as session:
        apply_context(session.connection(), ctx)
        yield session
