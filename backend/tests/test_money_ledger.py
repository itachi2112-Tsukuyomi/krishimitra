"""Pure money arithmetic and udhaar balances. No database. All amounts are SAMPLE values."""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app.ledger import PaymentRow, SaleRow, udhaar_by_customer
from app.money import format_inr, line_amount, money, today_ist

D = Decimal


@pytest.mark.parametrize(
    ("qty", "rate", "expected"),
    [
        ("2", "1400", D("2800.00")),
        ("5", "300", D("1500.00")),
        ("2.5", "1350.50", D("3376.25")),
        ("0.333", "10", D("3.33")),
        ("1", "0.005", D("0.01")),  # half-up: 0.005 -> 0.01
        ("1", "0.004", D("0.00")),
        ("3", "0", D("0.00")),
    ],
)
def test_line_amount_is_exact_and_rounds_half_up(qty: str, rate: str, expected: Decimal) -> None:
    assert line_amount(qty, rate) == expected


def test_rounding_is_symmetric_for_reversals() -> None:
    # Postgres round(numeric) rounds ties away from zero; so must we, or reversals drift.
    assert money("-0.005") == D("-0.01")
    assert line_amount("-1", "0.005") == -line_amount("1", "0.005")


def test_float_inputs_are_refused() -> None:
    with pytest.raises(TypeError):
        line_amount(0.1, 3)  # type: ignore[arg-type]


def test_today_is_the_indian_date_not_the_utc_date() -> None:
    # 20:00 UTC on 30 Oct is 01:30 IST on 31 Oct.
    assert today_ist(datetime(2026, 10, 30, 20, 0, tzinfo=UTC)) == date(2026, 10, 31)
    assert today_ist(datetime(2026, 10, 30, 18, 0, tzinfo=UTC)) == date(2026, 10, 30)


@pytest.mark.parametrize(
    ("amount", "text"),
    [
        (D("2800"), "₹2,800"),
        (D("1500.50"), "₹1,500.50"),
        (D("100000"), "₹1,00,000"),
        (D("1234567.5"), "₹12,34,567.50"),
        (D("999"), "₹999"),
        (D("-2800"), "-₹2,800"),
        (D("0"), "₹0"),
    ],
)
def test_indian_rupee_formatting(amount: Decimal, text: str) -> None:
    assert format_inr(amount) == text


def test_udhaar_credit_partial_payment_reversal_and_advance() -> None:
    ramesh, suresh, ganesh = uuid4(), uuid4(), uuid4()
    sales = [
        SaleRow(ramesh, D("2800.00"), D("0.00")),  # full credit
        SaleRow(ramesh, D("1200.00"), D("200.00")),  # partly paid: 1000 credit
        SaleRow(suresh, D("600.00"), D("600.00")),  # paid in full: no udhaar
        SaleRow(ganesh, D("900.00"), D("0.00")),
        SaleRow(ganesh, D("-900.00"), D("0.00")),  # the shop reversed it
    ]
    payments = [
        PaymentRow(ramesh, D("500.00")),
        PaymentRow(suresh, D("100.00")),  # paid more than owed -> advance
    ]
    result = udhaar_by_customer(sales, payments)

    assert result[ramesh].credit_given == D("3800.00")
    assert result[ramesh].repaid == D("500.00")
    assert result[ramesh].balance == D("3300.00")
    assert result[suresh].balance == D("-100.00")
    assert result[ganesh].balance == D("0.00")


def test_no_rows_no_udhaar() -> None:
    assert udhaar_by_customer([], []) == {}
