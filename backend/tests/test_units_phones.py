from decimal import Decimal

import pytest

from app.phones import from_whatsapp_id, normalize_phone
from app.units import to_acres


@pytest.mark.parametrize(
    ("value", "unit", "acres"),
    [
        ("3", "acre", Decimal("3.000")),
        ("2.5", "acre", Decimal("2.500")),
        (40, "guntha", Decimal("1.000")),
        (1, "guntha", Decimal("0.025")),  # exact: 1 acre = 40 guntha
        (20, "guntha", Decimal("0.500")),
        ("1", "hectare", Decimal("2.471")),  # 10000 / 4046.8564224 = 2.4710538...
        ("0.4047", "hectare", Decimal("1.000")),
    ],
)
def test_area_conversions(value: str | int, unit: str, acres: Decimal) -> None:
    assert to_acres(value, unit) == acres


@pytest.mark.parametrize("bad", ["0", "-1", "NaN", "Infinity"])
def test_area_must_be_a_positive_finite_number(bad: str) -> None:
    with pytest.raises(ValueError):
        to_acres(bad, "acre")


def test_area_refuses_floats() -> None:
    with pytest.raises(TypeError):
        to_acres(0.1, "acre")  # type: ignore[arg-type]


def test_unknown_area_unit() -> None:
    with pytest.raises(ValueError, match="unknown area unit"):
        to_acres("1", "bigha")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "raw",
    ["+91 60000 00001", "9160000 00001", "6000000001", "06000000001", "+91-6000-000-001",
     "0091 6000000001"],
)  # fmt: skip
def test_indian_numbers_normalise_to_e164(raw: str) -> None:
    assert normalize_phone(raw) == "+916000000001"


@pytest.mark.parametrize("raw", ["12345", "5000000001", "+91 5000000001", "+0123456789", "abc"])
def test_invalid_numbers_are_rejected(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_phone(raw)


def test_whatsapp_ids() -> None:
    assert from_whatsapp_id("916000000001") == "+916000000001"
    assert from_whatsapp_id("14155550123") == "+14155550123"
    with pytest.raises(ValueError):
        from_whatsapp_id("+916000000001")
