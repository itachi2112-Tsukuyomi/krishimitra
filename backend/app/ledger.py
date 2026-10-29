"""Shop-side udhaar (credit) balances — deterministic, from raw rows, no AI.

For each customer:
    credit_given = Σ (sale.amount − sale.paid_amount)     over sales and their reversals
    repaid       = Σ payment.amount                        over payments and their reversals
    balance      = credit_given − repaid                   (> 0: customer owes the shop,
                                                            < 0: customer paid in advance)
Reversal rows carry negated values, so plain sums are already correct.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from app.money import money

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class SaleRow:
    customer_id: UUID
    amount: Decimal
    paid_amount: Decimal


@dataclass(frozen=True)
class PaymentRow:
    customer_id: UUID
    amount: Decimal


@dataclass(frozen=True)
class Udhaar:
    customer_id: UUID
    credit_given: Decimal
    repaid: Decimal

    @property
    def balance(self) -> Decimal:
        return money(self.credit_given - self.repaid)


def udhaar_by_customer(
    sales: Iterable[SaleRow], payments: Iterable[PaymentRow]
) -> dict[UUID, Udhaar]:
    credit: dict[UUID, Decimal] = {}
    repaid: dict[UUID, Decimal] = {}
    for sale in sales:
        credit[sale.customer_id] = credit.get(sale.customer_id, ZERO) + (
            sale.amount - sale.paid_amount
        )
    for payment in payments:
        repaid[payment.customer_id] = repaid.get(payment.customer_id, ZERO) + payment.amount
    return {
        customer: Udhaar(
            customer, money(credit.get(customer, ZERO)), money(repaid.get(customer, ZERO))
        )
        for customer in credit.keys() | repaid.keys()
    }
