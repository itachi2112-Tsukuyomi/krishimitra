"""Shop sales, payments and farmer expenses at the database level (as km_app, no Python checks)."""

from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import sessionmaker

from app import expenses, farmers
from app.db import RequestContext
from tests.conftest import Market
from tests.factories import as_ctx, farmer_ctx
from tests.helpers import is_privilege_error, is_rls_violation

INSERT_SALE = (
    "INSERT INTO shop_sales (shop_id, branch_id, shop_customer_id, product_id, quantity,"
    " unit_price, amount, paid_amount, sold_on)"
    " VALUES (app_shop_id(), :branch, :customer, :product, :qty, :price, :amount, :paid,"
    " current_date) RETURNING id"
)


def sale_ids(engine: Engine, ctx) -> set[UUID]:
    return {row[0] for row in as_ctx(engine, ctx, "SELECT id FROM shop_sales")}


# ---------------------------------------------------------------- shop isolation


def test_each_shop_and_branch_sees_only_its_sales(app_engine: Engine, market: Market) -> None:
    m = market
    assert sale_ids(app_engine, m.a.owner) == {m.a_sale_f1, m.a_sale_f2}
    assert sale_ids(app_engine, m.a.manager) == {m.a_sale_f1, m.a_sale_f2}  # same branch
    assert sale_ids(app_engine, m.b.owner) == {m.b_sale_f1}
    second_branch_staff = RequestContext(
        actor="shop_user",
        shop_id=m.a.shop_id,
        branch_id=m.a.second_branch_id,
        shop_role="staff",
        shop_user_id=m.a.second_staff_id,
    )
    assert sale_ids(app_engine, second_branch_staff) == set()


def test_staff_cannot_record_a_sale_for_another_branch(app_engine: Engine, market: Market) -> None:
    m = market
    with pytest.raises(ProgrammingError) as excinfo:
        as_ctx(app_engine, m.a.staff, INSERT_SALE, branch=m.a.second_branch_id,
               customer=m.f1_at_a, product=m.dap, qty="1", price="1400.00",
               amount="1400.00", paid="0")  # fmt: skip
    assert is_rls_violation(excinfo.value)


def test_sale_cannot_use_another_shops_customer_or_product(
    app_engine: Engine, market: Market
) -> None:
    m = market
    base = {"branch": m.a.main_branch_id, "qty": "1", "price": "300.00", "amount": "300.00",
            "paid": "0"}  # fmt: skip
    with pytest.raises(IntegrityError, match="shop_sales_customer_same_shop"):
        as_ctx(app_engine, m.a.owner, INSERT_SALE, customer=m.f1_at_b, product=m.dap, **base)
    with pytest.raises(IntegrityError, match="unknown product"):
        as_ctx(app_engine, m.a.owner, INSERT_SALE, customer=m.f1_at_a, product=m.urea, **base)


# ---------------------------------------------------------------- money rules in the database


@pytest.mark.parametrize(
    ("amount", "paid", "constraint"),
    [
        ("2799.99", "0", "shop_sales_amount_is_quantity_times_price"),
        ("2800.00", "2800.01", "shop_sales_sign_rules"),
        ("2800.00", "-1", "shop_sales_sign_rules"),
    ],
)
def test_wrong_totals_cannot_be_stored(
    app_engine: Engine, market: Market, amount: str, paid: str, constraint: str
) -> None:
    m = market
    with pytest.raises(IntegrityError, match=constraint):
        as_ctx(app_engine, m.a.staff, INSERT_SALE, branch=m.a.main_branch_id, customer=m.f1_at_a,
               product=m.dap, qty="2", price="1400.00", amount=amount, paid=paid)  # fmt: skip


def test_sale_records_who_sold_it_and_snapshots_the_product(
    app_engine: Engine, market: Market
) -> None:
    m = market
    as_ctx(app_engine, m.a.owner, "UPDATE shop_products SET default_unit_price = 9999")
    [(by, name, unit, price)] = as_ctx(
        app_engine, m.a.owner,
        "SELECT recorded_by, product_name, unit, unit_price FROM shop_sales WHERE id = :id",
        id=m.a_sale_f1,
    )  # fmt: skip
    assert (by, name, unit, price) == (m.a.staff_id, "Sample DAP", "bag", Decimal("1400.00"))


@pytest.mark.parametrize(
    "table", ["shop_sales", "shop_customer_payments", "farm_expenses", "shop_sale_declines"]
)
@pytest.mark.parametrize("statement", ["UPDATE {t} SET id = id", "DELETE FROM {t}"])
def test_financial_rows_are_append_only(
    app_engine: Engine, market: Market, table: str, statement: str
) -> None:
    for ctx in (market.a.owner, farmer_ctx(market.f1)):
        with pytest.raises(ProgrammingError) as excinfo:
            as_ctx(app_engine, ctx, statement.format(t=table))
        assert is_privilege_error(excinfo.value)


# ---------------------------------------------------------------- reversals


def test_reversal_negates_the_original_exactly_whatever_the_caller_sends(
    app_engine: Engine, market: Market
) -> None:
    m = market
    [(reversal_id,)] = as_ctx(
        app_engine, m.a.manager,
        "INSERT INTO shop_sales (reverses_id, reason, sold_on, quantity, amount)"
        " VALUES (:id, 'Sample: wrong product', current_date, 999, 1) RETURNING id",
        id=m.a_sale_f1,
    )  # fmt: skip
    [row] = as_ctx(
        app_engine, m.a.owner,
        "SELECT quantity, amount, paid_amount, shop_customer_id FROM shop_sales WHERE id = :id",
        id=reversal_id,
    )  # fmt: skip
    assert tuple(row) == (Decimal("-2.000"), Decimal("-2800.00"), Decimal("0.00"), m.f1_at_a)


def test_reversal_rules(app_engine: Engine, market: Market) -> None:
    m = market
    reverse = (
        "INSERT INTO shop_sales (reverses_id, reason, sold_on)"
        " VALUES (:id, 'Sample reason', current_date) RETURNING id"
    )
    with pytest.raises(ProgrammingError) as excinfo:
        as_ctx(app_engine, m.a.staff, reverse, id=m.a_sale_f1)  # staff may not reverse
    assert is_rls_violation(excinfo.value)

    [(reversal_id,)] = as_ctx(app_engine, m.a.manager, reverse, id=m.a_sale_f1)
    with pytest.raises(IntegrityError, match="shop_sales_reverses_key"):
        as_ctx(app_engine, m.a.owner, reverse, id=m.a_sale_f1)
    with pytest.raises(IntegrityError, match="a reversal cannot be reversed"):
        as_ctx(app_engine, m.a.owner, reverse, id=reversal_id)
    with pytest.raises(IntegrityError, match="sale to reverse not found"):
        as_ctx(app_engine, m.b.owner, reverse, id=m.a_sale_f2)  # B cannot see A's sale


# ---------------------------------------------------------------- what farmers see


def test_farmer_sees_only_their_purchases_from_shops_with_purchase_link(
    app_engine: Engine, market: Market
) -> None:
    m = market
    assert sale_ids(app_engine, farmer_ctx(m.f1)) == {m.a_sale_f1}  # not B: no consent
    assert sale_ids(app_engine, farmer_ctx(m.f2)) == {m.a_sale_f2}

    with farmers.farmer_session(sessionmaker(app_engine), m.f1) as db:
        farmers.revoke_shop_consent(db, m.a.shop_id, "purchase_link")
    assert sale_ids(app_engine, farmer_ctx(m.f1)) == set()


@pytest.mark.parametrize("table", ["shop_customer_payments", "shop_products"])
def test_farmers_see_no_other_shop_data(app_engine: Engine, market: Market, table: str) -> None:
    assert as_ctx(app_engine, farmer_ctx(market.f1), f"SELECT * FROM {table}") == []  # noqa: S608


@pytest.mark.parametrize("role", ["owner", "manager", "staff"])
def test_shops_cannot_read_farmer_expenses_yet(
    app_engine: Engine, market: Market, role: str
) -> None:
    m = market
    with farmers.farmer_session(sessionmaker(app_engine), m.f1) as db:
        farmers.grant_shop_consent(db, m.a.shop_id, "season_summary")
        expenses.accept_shop_sale(db, m.a_sale_f1, m.f1_season)
    assert as_ctx(app_engine, getattr(m.a, role), "SELECT * FROM farm_expenses") == []
