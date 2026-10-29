"""RLS context must live exactly one transaction and never leak through the connection pool."""

from uuid import uuid4

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DataError
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import RequestContext, apply_context, session_scope

READ_CONTEXT = text(
    "SELECT app_actor(), app_shop_id(), app_branch_id(), app_shop_role(), app_shop_user_id(),"
    " app_farmer_id()"
)
EMPTY = (None, None, None, None, None, None)


def test_context_is_visible_inside_the_transaction(app_engine: Engine) -> None:
    ctx = RequestContext(
        actor="shop_user",
        shop_id=uuid4(),
        branch_id=uuid4(),
        shop_role="manager",
        shop_user_id=uuid4(),
    )
    with app_engine.begin() as conn:
        apply_context(conn, ctx)
        row = conn.execute(READ_CONTEXT).one()
    assert tuple(row) == (
        "shop_user",
        ctx.shop_id,
        ctx.branch_id,
        "manager",
        ctx.shop_user_id,
        None,
    )


def test_no_context_means_null_everywhere(app_engine: Engine) -> None:
    with app_engine.begin() as conn:
        assert tuple(conn.execute(READ_CONTEXT).one()) == EMPTY


@pytest.mark.parametrize("end_with_error", [False, True], ids=["commit", "rollback"])
def test_context_does_not_leak_to_next_transaction_on_same_connection(
    settings: Settings, migrated: None, end_with_error: bool
) -> None:
    # Pool of exactly one connection, so the second transaction must reuse the first's connection.
    engine = create_engine(settings.database_url, pool_size=1, max_overflow=0)
    try:
        try:
            with engine.begin() as conn:
                first_pid = conn.execute(text("SELECT pg_backend_pid()")).scalar_one()
                apply_context(conn, RequestContext(actor="farmer", farmer_id=uuid4()))
                if end_with_error:
                    raise RuntimeError("simulated failure mid-request")
        except RuntimeError:
            pass

        with engine.begin() as conn:
            second_pid = conn.execute(text("SELECT pg_backend_pid()")).scalar_one()
            row = conn.execute(READ_CONTEXT).one()
    finally:
        engine.dispose()

    assert first_pid == second_pid
    assert tuple(row) == EMPTY


def test_session_scope_sets_context_for_orm_sessions(app_engine: Engine) -> None:
    farmer_id = uuid4()
    factory = sessionmaker(app_engine)
    with session_scope(factory, RequestContext(actor="farmer", farmer_id=farmer_id)) as session:
        actor, current_farmer = session.execute(text("SELECT app_actor(), app_farmer_id()")).one()
    assert (actor, current_farmer) == ("farmer", farmer_id)


def test_garbage_uuid_in_context_fails_instead_of_matching(app_engine: Engine) -> None:
    with pytest.raises(DataError), app_engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.shop_id', 'not-a-uuid', true)"))
        conn.execute(text("SELECT app_shop_id()"))
