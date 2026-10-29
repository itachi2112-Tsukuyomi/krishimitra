"""Farmer expenses: accepting a shop's sale, manual entries, and corrections.

Every function takes a Session from farmers.farmer_session(), so RLS limits it to one farmer.
Amounts are computed here with app.money; the database re-checks them. Expenses are never
edited: a correction is a reversal (negated copy, made by a DB trigger) plus a new entry, in
one transaction.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.audit import audit_farmer_action
from app.money import line_amount, money, quantity, today_ist

ExpenseCategory = Literal[
    "seed", "fertilizer", "pesticide", "labour", "machinery", "irrigation", "transport", "other"
]
Number = Decimal | int | str


class AmountMismatchError(ValueError):
    """The stated total disagrees with quantity × rate. The farmer must choose (never guess)."""

    def __init__(self, stated: Decimal, computed: Decimal) -> None:
        super().__init__(f"stated amount {stated} but quantity × rate = {computed}")
        self.stated = stated
        self.computed = computed


# ---------------------------------------------------------------- shop sales -> expenses


@dataclass(frozen=True)
class PendingSale:
    sale_id: UUID
    shop_id: UUID
    shop_name: str
    product_name: str
    quantity: Decimal
    unit: str
    amount: Decimal
    paid_amount: Decimal
    credit_amount: Decimal
    sold_on: date
    is_cancellation: bool  # the shop reversed a purchase the farmer had already added


_PENDING = text("""
    SELECT s.id, s.shop_id, sh.name, s.product_name, s.quantity, s.unit, s.amount,
           s.paid_amount, s.amount - s.paid_amount, s.sold_on, s.reverses_id IS NOT NULL
    FROM shop_sales s JOIN shops sh ON sh.id = s.shop_id
    WHERE NOT EXISTS (SELECT 1 FROM farm_expenses e WHERE e.shop_sale_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM shop_sale_declines d WHERE d.shop_sale_id = s.id)
      AND (
        -- an ordinary sale the shop has not cancelled
        (s.reverses_id IS NULL
         AND NOT EXISTS (SELECT 1 FROM shop_sales r WHERE r.reverses_id = s.id))
        OR
        -- a cancellation of a sale the farmer accepted and has not reversed themselves
        (s.reverses_id IS NOT NULL
         AND EXISTS (SELECT 1 FROM farm_expenses e
                     WHERE e.shop_sale_id = s.reverses_id
                       AND NOT EXISTS (SELECT 1 FROM farm_expenses x WHERE x.reverses_id = e.id))))
    ORDER BY s.sold_on, s.created_at
""")


def pending_shop_sales(db: Session) -> list[PendingSale]:
    """Shop sales waiting for the farmer's Yes/No. Only shops with 'purchase_link' consent."""
    return [PendingSale(*row) for row in db.execute(_PENDING)]


def accept_shop_sale(db: Session, sale_id: UUID, season_id: UUID) -> UUID:
    """Adds the shop's sale to a season. The DB copies every value from the sale; a shop
    cancellation goes into the season of the purchase it cancels. Idempotent."""
    existing = db.execute(
        text("SELECT id FROM farm_expenses WHERE shop_sale_id = :id"), {"id": sale_id}
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    expense_id = db.execute(
        text(
            "INSERT INTO farm_expenses (farmer_id, season_id, shop_sale_id)"
            " VALUES (app_farmer_id(), :season_id, :sale_id) RETURNING id"
        ),
        {"season_id": season_id, "sale_id": sale_id},
    ).scalar_one()
    audit_farmer_action(db, "expense.added_from_shop_sale", "farm_expense", expense_id)
    return expense_id


def decline_shop_sale(db: Session, sale_id: UUID) -> None:
    db.execute(
        text(
            "INSERT INTO shop_sale_declines (farmer_id, shop_sale_id)"
            " VALUES (app_farmer_id(), :id) ON CONFLICT (shop_sale_id) DO NOTHING"
        ),
        {"id": sale_id},
    )


# ---------------------------------------------------------------- manual expenses


def add_manual_expense(
    db: Session,
    *,
    season_id: UUID,
    category: ExpenseCategory,
    item: str,
    paid: Number,
    amount: Number | None = None,
    qty: Number | None = None,
    rate: Number | None = None,
    unit: str | None = None,
    supplier_name: str | None = None,
    spent_on: date | None = None,
    source: Literal["manual", "ai_draft"] = "manual",
) -> UUID:
    """Give either `amount`, or `qty` and `rate` (we multiply). `paid` is what was paid now;
    the rest is credit owed to `supplier_name`."""
    computed = line_amount(qty, rate) if qty is not None and rate is not None else None
    if amount is None:
        if computed is None:
            raise ValueError("give an amount, or both quantity and rate")
        total = computed
    else:
        total = money(amount)
        if computed is not None and computed != total:
            raise AmountMismatchError(stated=total, computed=computed)

    paid_now = money(paid)
    if not Decimal(0) <= paid_now <= total:
        raise ValueError("paid must be between 0 and the total")
    if paid_now < total and not (supplier_name and supplier_name.strip()):
        raise ValueError("credit needs a supplier_name: who is owed the rest?")
    day = spent_on or today_ist()
    if day > today_ist():
        raise ValueError("date cannot be in the future")

    expense_id = db.execute(
        text(
            "INSERT INTO farm_expenses (farmer_id, season_id, category, item, quantity, unit,"
            " rate, amount, paid_at_purchase, supplier_name, spent_on, source)"
            " VALUES (app_farmer_id(), :season_id, :category, :item, :qty, :unit, :rate,"
            " :amount, :paid, :supplier, :spent_on, :source) RETURNING id"
        ),
        {
            "season_id": season_id,
            "category": category,
            "item": " ".join(item.split()),
            "qty": quantity(qty) if qty is not None else None,
            "unit": unit,
            "rate": money(rate) if rate is not None else None,
            "amount": total,
            "paid": paid_now,
            "supplier": supplier_name.strip() if supplier_name else None,
            "spent_on": day,
            "source": source,
        },
    ).scalar_one()
    audit_farmer_action(db, "expense.added", "farm_expense", expense_id, meta={"source": source})
    return expense_id


# ---------------------------------------------------------------- corrections


def reverse_expense(db: Session, expense_id: UUID) -> UUID:
    """Cancels an expense with an exact negated copy (made by the database)."""
    reversal_id = db.execute(
        text(
            "INSERT INTO farm_expenses (farmer_id, reverses_id, spent_on)"
            " VALUES (app_farmer_id(), :id, :today) RETURNING id"
        ),
        {"id": expense_id, "today": today_ist()},
    ).scalar_one()
    audit_farmer_action(db, "expense.reversed", "farm_expense", expense_id)
    return reversal_id


def correct_expense(db: Session, expense_id: UUID, **new_values: object) -> UUID:
    """Reversal of the old entry + a new manual entry, in the caller's single transaction.
    Shop purchases cannot be corrected by the farmer — only reversed (the shop owns the bill)."""
    source = db.execute(
        text("SELECT source FROM farm_expenses WHERE id = :id"), {"id": expense_id}
    ).scalar_one_or_none()
    if source is None:
        raise LookupError("expense not found")
    if source == "shop_sale":
        raise ValueError("a shop purchase can only be reversed; ask the shop to fix the bill")
    reverse_expense(db, expense_id)
    return add_manual_expense(db, **new_values)  # type: ignore[arg-type]


# ---------------------------------------------------------------- listing


@dataclass(frozen=True)
class ExpenseLine:
    id: UUID
    category: str
    item: str
    quantity: Decimal | None
    unit: str | None
    rate: Decimal | None
    amount: Decimal
    paid_at_purchase: Decimal
    supplier: str | None
    spent_on: date
    source: str
    reverses_id: UUID | None
    reversed: bool


def list_expenses(db: Session, season_id: UUID) -> list[ExpenseLine]:
    """Every line including reversals (history is never hidden)."""
    rows = db.execute(
        text(
            "SELECT e.id, e.category, e.item, e.quantity, e.unit, e.rate, e.amount,"
            " e.paid_at_purchase, COALESCE(s.name, e.supplier_name), e.spent_on, e.source,"
            " e.reverses_id,"
            " EXISTS (SELECT 1 FROM farm_expenses r WHERE r.reverses_id = e.id)"
            " FROM farm_expenses e LEFT JOIN shops s ON s.id = e.supplier_shop_id"
            " WHERE e.season_id = :season_id ORDER BY e.spent_on, e.created_at"
        ),
        {"season_id": season_id},
    )
    return [ExpenseLine(*row) for row in rows]
