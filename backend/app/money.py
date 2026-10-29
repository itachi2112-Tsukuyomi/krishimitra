"""Exact money arithmetic. The only place rupee amounts are calculated.

Rounding is ROUND_HALF_UP to 2 places (ties away from zero), which is exactly what
Postgres round(numeric, 2) does — the database CHECK constraints re-verify every total.
AI never calls these with numbers it made up: it only extracts quantity/rate/amount fields,
and these functions do the arithmetic.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from app.units import to_decimal

MONEY_PLACES = Decimal("0.01")
QUANTITY_PLACES = Decimal("0.001")

# India has one time zone and no daylight saving, so a fixed offset is exact.
IST = timezone(timedelta(hours=5, minutes=30), "IST")


def money(value: Decimal | int | str) -> Decimal:
    return to_decimal(value).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)


def quantity(value: Decimal | int | str) -> Decimal:
    return to_decimal(value).quantize(QUANTITY_PLACES, rounding=ROUND_HALF_UP)


def line_amount(qty: Decimal | int | str, rate: Decimal | int | str) -> Decimal:
    """quantity × rate, rounded once at the end (never round the inputs twice)."""
    return money(to_decimal(qty) * to_decimal(rate))


def today_ist(now: datetime | None = None) -> date:
    """The farmer's and shop's calendar date — not the UTC date of the server."""
    return (now or datetime.now(IST)).astimezone(IST).date()


def format_inr(amount: Decimal) -> str:
    """Indian digit grouping: 1234567.5 -> '₹12,34,567.50'. Whole rupees drop the paise."""
    value = money(amount)
    sign = "-" if value < 0 else ""
    rupees, paise = f"{abs(value):.2f}".split(".")
    if len(rupees) > 3:
        head, tail = rupees[:-3], rupees[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        rupees = ",".join(groups) + "," + tail
    return f"{sign}₹{rupees}" + ("" if paise == "00" else f".{paise}")
