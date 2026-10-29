"""Shop sale -> farmer expense linking, manual expenses and corrections (farmer side).

All amounts are SAMPLE values. Each farmer action runs in its own farmer_session, exactly
as the WhatsApp worker will do in Step 6.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from app import expenses, farmers
from app.money import today_ist
from tests.conftest import Market
from tests.factories import SAMPLE_PHONES, as_ctx, farmer_ctx, seed_farmer

D = Decimal
FarmerSession = Callable[[UUID], AbstractContextManager[Session]]


@pytest.fixture
def as_farmer(app_engine: Engine) -> FarmerSession:
    factory = sessionmaker(app_engine)
    return lambda farmer_id: farmers.farmer_session(factory, farmer_id)


def reverse_sale(engine: Engine, market: Market, sale_id: UUID) -> UUID:
    return as_ctx(
        engine,
        market.a.manager,
        "INSERT INTO shop_sales (reverses_id, reason, sold_on)"
        " VALUES (:id, 'Sample: billed by mistake', current_date) RETURNING id",
        id=sale_id,
    )[0][0]


def net_total(lines: list[expenses.ExpenseLine]) -> Decimal:
    return sum((line.amount for line in lines), D("0.00"))


# ---------------------------------------------------------------- shop sale -> expense


def test_accepting_a_credit_purchase_copies_the_sale_exactly(
    as_farmer: FarmerSession, market: Market
) -> None:
    m = market
    with as_farmer(m.f1) as db:
        [pending] = expenses.pending_shop_sales(db)
        assert (pending.shop_name, pending.product_name, pending.amount, pending.credit_amount) == (
            "Sample Shop A",
            "Sample DAP",
            D("2800.00"),
            D("2800.00"),
        )
        expense_id = expenses.accept_shop_sale(db, m.a_sale_f1, m.f1_season)
        assert expenses.accept_shop_sale(db, m.a_sale_f1, m.f1_season) == expense_id  # idempotent
        assert expenses.pending_shop_sales(db) == []
        [line] = expenses.list_expenses(db, m.f1_season)

    # A credit (udhaar) purchase is a full expense even though nothing was paid yet.
    assert (line.category, line.item, line.quantity, line.rate) == (
        "fertilizer",
        "Sample DAP",
        D("2.000"),
        D("1400.00"),
    )
    assert (line.amount, line.paid_at_purchase, line.supplier, line.source) == (
        D("2800.00"),
        D("0.00"),
        "Sample Shop A",
        "shop_sale",
    )


def test_farmer_cannot_change_the_amount_of_a_shop_purchase(
    app_engine: Engine, market: Market
) -> None:
    m = market
    as_ctx(
        app_engine,
        farmer_ctx(m.f1),
        "INSERT INTO farm_expenses (farmer_id, season_id, shop_sale_id, amount, paid_at_purchase,"
        " category, item, spent_on) VALUES (app_farmer_id(), :season, :sale, 1, 1, 'other', 'x',"
        " current_date)",
        season=m.f1_season,
        sale=m.a_sale_f1,
    )
    [(amount, paid)] = as_ctx(
        app_engine, farmer_ctx(m.f1), "SELECT amount, paid_at_purchase FROM farm_expenses"
    )
    assert (amount, paid) == (D("2800.00"), D("0.00"))


def test_nobody_can_accept_someone_elses_purchase(as_farmer: FarmerSession, market: Market) -> None:
    m = market
    for farmer, sale in [(m.f2, m.a_sale_f1), (m.f1, m.b_sale_f1)]:  # other farmer; no consent
        with pytest.raises(ProgrammingError, match="not available to this farmer"):
            with as_farmer(farmer) as db:
                season = m.f2_season if farmer == m.f2 else m.f1_season
                expenses.accept_shop_sale(db, sale, season)


def test_revoking_purchase_link_stops_new_links_but_keeps_accepted_ones(
    as_farmer: FarmerSession, market: Market
) -> None:
    m = market
    with as_farmer(m.f2) as db:
        expenses.accept_shop_sale(db, m.a_sale_f2, m.f2_season)
        farmers.revoke_shop_consent(db, m.a.shop_id, "purchase_link")
    with as_farmer(m.f2) as db:
        assert expenses.pending_shop_sales(db) == []
        assert net_total(expenses.list_expenses(db, m.f2_season)) == D("1400.00")


def test_declined_sales_stop_asking(as_farmer: FarmerSession, market: Market) -> None:
    m = market
    with as_farmer(m.f1) as db:
        expenses.decline_shop_sale(db, m.a_sale_f1)
        expenses.decline_shop_sale(db, m.a_sale_f1)  # idempotent
        assert expenses.pending_shop_sales(db) == []


def test_shop_cancels_before_the_farmer_answers(
    app_engine: Engine, as_farmer: FarmerSession, market: Market
) -> None:
    reverse_sale(app_engine, market, market.a_sale_f1)
    with as_farmer(market.f1) as db:
        assert expenses.pending_shop_sales(db) == []  # nothing to add, nothing to cancel


def test_shop_cancels_after_the_farmer_accepted(
    app_engine: Engine, as_farmer: FarmerSession, market: Market
) -> None:
    m = market
    with as_farmer(m.f1) as db:
        original = expenses.accept_shop_sale(db, m.a_sale_f1, m.f1_season)
    cancellation = reverse_sale(app_engine, m, m.a_sale_f1)

    with as_farmer(m.f1) as db:
        [pending] = expenses.pending_shop_sales(db)
        assert pending.sale_id == cancellation and pending.is_cancellation
        assert pending.amount == D("-2800.00")
        # Even if the bot passed a different season, the reversal lands in the original's season.
        reversal = expenses.accept_shop_sale(db, cancellation, m.f1_season)
        lines = expenses.list_expenses(db, m.f1_season)
    assert {line.id: line.reverses_id for line in lines} == {original: None, reversal: original}
    assert net_total(lines) == D("0.00")


def test_farmer_reversal_of_a_purchase_hides_a_later_shop_cancellation(
    app_engine: Engine, as_farmer: FarmerSession, market: Market
) -> None:
    m = market
    with as_farmer(m.f1) as db:
        original = expenses.accept_shop_sale(db, m.a_sale_f1, m.f1_season)
        expenses.reverse_expense(db, original)  # "I pressed Yes by mistake"
    reverse_sale(app_engine, m, m.a_sale_f1)
    with as_farmer(m.f1) as db:
        assert expenses.pending_shop_sales(db) == []
        assert net_total(expenses.list_expenses(db, m.f1_season)) == D("0.00")


# ---------------------------------------------------------------- manual expenses


def test_manual_labour_expense_quantity_times_rate(
    as_farmer: FarmerSession, market: Market
) -> None:
    with as_farmer(market.f1) as db:
        expenses.add_manual_expense(
            db, season_id=market.f1_season, category="labour", item="Sample harvesting labour",
            qty=5, rate="300", unit="person-day", paid="1500",
        )  # fmt: skip
        [line] = expenses.list_expenses(db, market.f1_season)
    assert (line.amount, line.paid_at_purchase, line.source) == (
        D("1500.00"),
        D("1500.00"),
        "manual",
    )


def test_manual_credit_purchase_from_a_non_participating_shop(
    as_farmer: FarmerSession, market: Market
) -> None:
    with as_farmer(market.f1) as db:
        expenses.add_manual_expense(
            db, season_id=market.f1_season, category="fertilizer", item="Sample urea",
            amount="1200", paid="200", supplier_name="Sample Other Shop",
        )  # fmt: skip
        [line] = expenses.list_expenses(db, market.f1_season)
    assert (line.amount, line.paid_at_purchase, line.supplier) == (
        D("1200.00"),
        D("200.00"),
        "Sample Other Shop",
    )


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"amount": "1000", "qty": 4, "rate": "300", "paid": "0", "supplier_name": "X"},
         expenses.AmountMismatchError),
        ({"paid": "0"}, ValueError),  # no amount and no quantity/rate
        ({"amount": "1000", "paid": "1200"}, ValueError),  # paid more than the total
        ({"amount": "1000", "paid": "0"}, ValueError),  # credit, but owed to whom?
        ({"amount": 0.1, "paid": "0"}, TypeError),  # floats are refused
        ({"amount": "1000", "paid": "1000", "spent_on": today_ist() + timedelta(days=1)},
         ValueError),
    ],
)  # fmt: skip
def test_bad_manual_expenses_are_refused_before_the_database(
    as_farmer: FarmerSession, market: Market, kwargs: dict, error: type[Exception]
) -> None:
    with pytest.raises(error):
        with as_farmer(market.f1) as db:
            expenses.add_manual_expense(
                db, season_id=market.f1_season, category="other", item="Sample", **kwargs
            )


def test_database_rejects_a_wrong_total_even_if_python_is_bypassed(
    app_engine: Engine, market: Market
) -> None:
    with pytest.raises(IntegrityError, match="farm_expenses_amount_is_quantity_times_rate"):
        as_ctx(
            app_engine,
            farmer_ctx(market.f1),
            "INSERT INTO farm_expenses (farmer_id, season_id, category, item, quantity, rate,"
            " amount, paid_at_purchase, spent_on) VALUES (app_farmer_id(), :s, 'labour', 'x',"
            " 4, 300, 1000, 1000, current_date)",
            s=market.f1_season,
        )


def test_no_expenses_before_privacy_consent_or_in_someone_elses_season(
    app_engine: Engine, as_farmer: FarmerSession, market: Market
) -> None:
    f3 = seed_farmer(app_engine, SAMPLE_PHONES[12], accept_privacy=False)
    with pytest.raises(ProgrammingError):
        with as_farmer(f3) as db:
            expenses.add_manual_expense(
                db, season_id=market.f1_season, category="other", item="x", amount=1, paid=1
            )
    with pytest.raises(IntegrityError, match="farm_expenses_season_same_farmer"):
        with as_farmer(market.f2) as db:
            expenses.add_manual_expense(
                db, season_id=market.f1_season, category="other", item="x", amount=1, paid=1
            )


# ---------------------------------------------------------------- corrections


def test_correction_is_a_reversal_plus_a_new_entry(
    as_farmer: FarmerSession, market: Market
) -> None:
    m = market
    with as_farmer(m.f1) as db:
        wrong = expenses.add_manual_expense(
            db, season_id=m.f1_season, category="labour", item="Sample labour",
            qty=4, rate="300", paid="1200",
        )  # fmt: skip
    with as_farmer(m.f1) as db:
        expenses.correct_expense(
            db, wrong, season_id=m.f1_season, category="labour", item="Sample labour",
            qty=5, rate="300", paid="1500",
        )  # fmt: skip
        lines = expenses.list_expenses(db, m.f1_season)
    assert [line.amount for line in lines] == [D("1200.00"), D("-1200.00"), D("1500.00")]
    assert net_total(lines) == D("1500.00")
    assert lines[0].reversed and lines[1].reverses_id == wrong


def test_reversal_rules_for_farmers(as_farmer: FarmerSession, market: Market) -> None:
    m = market
    with as_farmer(m.f1) as db:
        entry = expenses.add_manual_expense(
            db, season_id=m.f1_season, category="other", item="x", amount=10, paid=10
        )
        reversal = expenses.reverse_expense(db, entry)
    with pytest.raises(IntegrityError, match="farm_expenses_reverses_key"):
        with as_farmer(m.f1) as db:
            expenses.reverse_expense(db, entry)
    with pytest.raises(IntegrityError, match="a reversal cannot be reversed"):
        with as_farmer(m.f1) as db:
            expenses.reverse_expense(db, reversal)
    with pytest.raises(IntegrityError, match="expense to reverse not found"):
        with as_farmer(m.f2) as db:
            expenses.reverse_expense(db, entry)  # not theirs: invisible


def test_shop_purchases_can_be_reversed_but_not_corrected(
    as_farmer: FarmerSession, market: Market
) -> None:
    m = market
    with as_farmer(m.f1) as db:
        linked = expenses.accept_shop_sale(db, m.a_sale_f1, m.f1_season)
    with pytest.raises(ValueError, match="can only be reversed"):
        with as_farmer(m.f1) as db:
            expenses.correct_expense(
                db, linked, season_id=m.f1_season, category="fertilizer", item="x",
                amount=1, paid=1,
            )  # fmt: skip
