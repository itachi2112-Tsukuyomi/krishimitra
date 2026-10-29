"""Exact unit conversions with Decimal (never float).

Every factor here is a definition, not measured or regional data:
- 1 acre = 43,560 sq ft and 1 guntha = 1,089 sq ft, so 1 acre = 40 guntha exactly.
- 1 international acre = 4,046.8564224 m² exactly; 1 hectare = 10,000 m².
Mass units (kg, quintal, tonne) arrive in Step 5. Bags have no fixed weight and are never
converted without a weight the shop or farmer states.
"""

from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

AreaUnit = Literal["acre", "guntha", "hectare"]

GUNTHA_PER_ACRE = Decimal(40)
SQ_M_PER_ACRE = Decimal("4046.8564224")
SQ_M_PER_HECTARE = Decimal(10000)
AREA_PLACES = Decimal("0.001")  # matches numeric(9, 3); 1 guntha = 0.025 acre exactly


def to_decimal(value: Decimal | int | str) -> Decimal:
    """Reject floats: 0.1 as a float is not 0.1, and money/area must be exact."""
    if isinstance(value, float):
        raise TypeError("use Decimal, int or str, never float")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError("value must be a finite number")
    return result


def to_acres(value: Decimal | int | str, unit: AreaUnit) -> Decimal:
    area = to_decimal(value)
    if area <= 0:
        raise ValueError("area must be greater than zero")
    if unit == "acre":
        acres = area
    elif unit == "guntha":
        acres = area / GUNTHA_PER_ACRE
    elif unit == "hectare":
        acres = area * SQ_M_PER_HECTARE / SQ_M_PER_ACRE
    else:
        raise ValueError(f"unknown area unit: {unit}")
    return acres.quantize(AREA_PLACES, rounding=ROUND_HALF_UP)
