"""Shop products, sales, udhaar repayments and the udhaar list.

Money is computed here with app.money (never by the client, never by AI), and Postgres
re-checks it (amount = round(quantity × price, 2)). Sales and payments are never edited:
a mistake is fixed with a reversal (owner/manager, reason required) and a new entry.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit_shop_action
from app.auth import CurrentShopUser, ShopPrincipal, require_role, shop_session
from app.ledger import PaymentRow, SaleRow, udhaar_by_customer
from app.money import line_amount, today_ist
from app.shops import Name, violated_constraint

router = APIRouter(prefix="/api", tags=["sales"])

Quantity = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3)]
Price = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
PositiveMoney = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]
Weight = Annotated[Decimal, Field(gt=0, max_digits=10, decimal_places=3)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]
ProductCategory = Literal["seed", "fertilizer", "pesticide", "other"]
ProductUnit = Literal["bag", "kg", "gram", "litre", "ml", "packet", "bottle", "piece"]

UNPROCESSABLE = status.HTTP_422_UNPROCESSABLE_CONTENT


def _write_branch(db: Session, principal: ShopPrincipal, requested: UUID | None) -> UUID:
    """Managers and staff always write to their own branch; owners must say which branch."""
    if principal.branch_id is not None:
        if requested is not None and requested != principal.branch_id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "you can only record for your branch")
        return principal.branch_id
    if requested is None:
        raise HTTPException(UNPROCESSABLE, "branch_id is required for owners")
    if db.execute(text("SELECT 1 FROM branches WHERE id = :id"), {"id": requested}).first() is None:
        raise HTTPException(UNPROCESSABLE, "unknown branch")
    return requested


def _ensure_customer(db: Session, customer_id: UUID) -> None:
    found = db.execute(text("SELECT 1 FROM shop_customers WHERE id = :id"), {"id": customer_id})
    if found.first() is None:
        raise HTTPException(UNPROCESSABLE, "unknown customer")


def _check_date(day: date | None) -> date:
    today = today_ist()
    day = day or today
    if day > today:
        raise HTTPException(UNPROCESSABLE, "date cannot be in the future")
    return day


# ---------------------------------------------------------------- products


class ProductIn(BaseModel):
    name: Name
    category: ProductCategory
    unit: ProductUnit
    unit_weight_kg: Weight | None = None
    default_unit_price: Price | None = None


class ProductPatch(BaseModel):
    unit_weight_kg: Weight | None = None
    default_unit_price: Price | None = None
    is_active: bool | None = None


class ProductOut(BaseModel):
    id: UUID
    name: str
    category: str
    unit: str
    unit_weight_kg: Decimal | None
    default_unit_price: Decimal | None
    is_active: bool


_PRODUCT = (
    "SELECT id, name, category, unit, unit_weight_kg, default_unit_price, is_active"
    " FROM shop_products"
)


@router.get("/products")
def list_products(
    request: Request, principal: CurrentShopUser, include_inactive: bool = False
) -> list[ProductOut]:
    with shop_session(request, principal) as db:
        rows = db.execute(
            text(_PRODUCT + " WHERE (:all OR is_active) ORDER BY name"), {"all": include_inactive}
        ).all()
    return [ProductOut.model_validate(r, from_attributes=True) for r in rows]


@router.post("/products", status_code=status.HTTP_201_CREATED)
def create_product(body: ProductIn, request: Request, principal: CurrentShopUser) -> ProductOut:
    require_role(principal, "owner", "manager")
    try:
        with shop_session(request, principal) as db:
            product_id = db.execute(
                text(
                    "INSERT INTO shop_products"
                    " (shop_id, name, category, unit, unit_weight_kg, default_unit_price)"
                    " VALUES (:shop_id, :name, :category, :unit, :weight, :price) RETURNING id"
                ),
                {
                    "shop_id": principal.shop_id,
                    "name": body.name,
                    "category": body.category,
                    "unit": body.unit,
                    "weight": body.unit_weight_kg,
                    "price": body.default_unit_price,
                },
            ).scalar_one()
            audit_shop_action(db, principal, "product.created", "shop_product", product_id)
            row = db.execute(text(_PRODUCT + " WHERE id = :id"), {"id": product_id}).one()
    except IntegrityError as exc:
        if violated_constraint(exc) == "shop_products_shop_name_key":
            raise HTTPException(
                status.HTTP_409_CONFLICT, "a product with this name exists"
            ) from None
        raise
    return ProductOut.model_validate(row, from_attributes=True)


@router.patch("/products/{product_id}")
def update_product(
    product_id: UUID, body: ProductPatch, request: Request, principal: CurrentShopUser
) -> ProductOut:
    require_role(principal, "owner", "manager")
    with shop_session(request, principal) as db:
        row = db.execute(
            text(
                "UPDATE shop_products SET"
                " unit_weight_kg = COALESCE(:weight, unit_weight_kg),"
                " default_unit_price = COALESCE(:price, default_unit_price),"
                " is_active = COALESCE(:active, is_active)"
                " WHERE id = :id RETURNING id, name, category, unit, unit_weight_kg,"
                " default_unit_price, is_active"
            ),
            {
                "id": product_id,
                "weight": body.unit_weight_kg,
                "price": body.default_unit_price,
                "active": body.is_active,
            },
        ).one_or_none()
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "product not found")
        audit_shop_action(db, principal, "product.updated", "shop_product", product_id)
    return ProductOut.model_validate(row, from_attributes=True)


# ---------------------------------------------------------------- sales


class SaleIn(BaseModel):
    customer_id: UUID
    product_id: UUID
    quantity: Quantity
    unit_price: Price | None = None  # defaults to the product's price
    paid_amount: Money  # 0 = full credit (udhaar); equal to the bill = fully paid
    sold_on: date | None = None
    branch_id: UUID | None = None


class ReverseIn(BaseModel):
    reason: Reason


class SaleOut(BaseModel):
    id: UUID
    branch_id: UUID
    customer_id: UUID
    customer_name: str
    product_id: UUID
    product_name: str
    category: str
    unit: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal
    paid_amount: Decimal
    credit_amount: Decimal
    sold_on: date
    reverses_id: UUID | None
    reason: str | None
    created_at: datetime


_SALE = (
    "SELECT s.id, s.branch_id, s.shop_customer_id AS customer_id, c.display_name AS customer_name,"
    " s.product_id, s.product_name, s.category, s.unit, s.quantity, s.unit_price, s.amount,"
    " s.paid_amount, s.amount - s.paid_amount AS credit_amount, s.sold_on, s.reverses_id,"
    " s.reason, s.created_at"
    " FROM shop_sales s JOIN shop_customers c ON c.id = s.shop_customer_id"
)


@router.get("/sales")
def list_sales(
    request: Request, principal: CurrentShopUser, customer_id: UUID | None = None, limit: int = 100
) -> list[SaleOut]:
    with shop_session(request, principal) as db:
        rows = db.execute(
            text(
                _SALE + " WHERE (CAST(:customer AS uuid) IS NULL OR s.shop_customer_id = :customer)"
                " ORDER BY s.created_at DESC LIMIT :limit"
            ),
            {"customer": customer_id, "limit": max(1, min(limit, 500))},
        ).all()
    return [SaleOut.model_validate(r, from_attributes=True) for r in rows]


@router.post("/sales", status_code=status.HTTP_201_CREATED)
def record_sale(body: SaleIn, request: Request, principal: CurrentShopUser) -> SaleOut:
    """Any shop user records a sale for their branch. Udhaar = amount − paid_amount."""
    sold_on = _check_date(body.sold_on)
    with shop_session(request, principal) as db:
        branch_id = _write_branch(db, principal, body.branch_id)
        _ensure_customer(db, body.customer_id)
        product = db.execute(
            text("SELECT default_unit_price, is_active FROM shop_products WHERE id = :id"),
            {"id": body.product_id},
        ).one_or_none()
        if product is None or not product.is_active:
            raise HTTPException(UNPROCESSABLE, "unknown or inactive product")
        unit_price = body.unit_price if body.unit_price is not None else product.default_unit_price
        if unit_price is None:
            raise HTTPException(UNPROCESSABLE, "unit_price is required: product has no price")

        amount = line_amount(body.quantity, unit_price)
        if body.paid_amount > amount:
            raise HTTPException(UNPROCESSABLE, "paid amount is more than the bill")

        sale_id = db.execute(
            text(
                "INSERT INTO shop_sales (shop_id, branch_id, shop_customer_id, product_id,"
                " quantity, unit_price, amount, paid_amount, sold_on)"
                " VALUES (:shop_id, :branch_id, :customer_id, :product_id,"
                " :quantity, :unit_price, :amount, :paid, :sold_on) RETURNING id"
            ),
            {
                "shop_id": principal.shop_id,
                "branch_id": branch_id,
                "customer_id": body.customer_id,
                "product_id": body.product_id,
                "quantity": body.quantity,
                "unit_price": unit_price,
                "amount": amount,
                "paid": body.paid_amount,
                "sold_on": sold_on,
            },
        ).scalar_one()
        audit_shop_action(db, principal, "sale.recorded", "shop_sale", sale_id)
        row = db.execute(text(_SALE + " WHERE s.id = :id"), {"id": sale_id}).one()
    return SaleOut.model_validate(row, from_attributes=True)


@router.post("/sales/{sale_id}/reverse", status_code=status.HTTP_201_CREATED)
def reverse_sale(
    sale_id: UUID, body: ReverseIn, request: Request, principal: CurrentShopUser
) -> SaleOut:
    """Cancels a sale with a negated copy. Record the corrected sale separately."""
    require_role(principal, "owner", "manager")
    try:
        with shop_session(request, principal) as db:
            original = db.execute(
                text("SELECT reverses_id FROM shop_sales WHERE id = :id"), {"id": sale_id}
            ).one_or_none()
            if original is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "sale not found")
            if original.reverses_id is not None:
                raise HTTPException(status.HTTP_409_CONFLICT, "a reversal cannot be reversed")
            reversal_id = db.execute(
                text(
                    "INSERT INTO shop_sales (reverses_id, reason, sold_on)"
                    " VALUES (:id, :reason, :today) RETURNING id"
                ),
                {"id": sale_id, "reason": body.reason, "today": today_ist()},
            ).scalar_one()
            audit_shop_action(db, principal, "sale.reversed", "shop_sale", sale_id)
            row = db.execute(text(_SALE + " WHERE s.id = :id"), {"id": reversal_id}).one()
    except IntegrityError as exc:
        if violated_constraint(exc) == "shop_sales_reverses_key":
            raise HTTPException(status.HTTP_409_CONFLICT, "this sale is already reversed") from None
        raise
    return SaleOut.model_validate(row, from_attributes=True)


# ---------------------------------------------------------------- udhaar repayments


class PaymentIn(BaseModel):
    customer_id: UUID
    amount: PositiveMoney
    paid_on: date | None = None
    branch_id: UUID | None = None


class PaymentOut(BaseModel):
    id: UUID
    branch_id: UUID
    customer_id: UUID
    amount: Decimal
    paid_on: date
    reverses_id: UUID | None
    reason: str | None
    created_at: datetime


_PAYMENT = (
    "SELECT id, branch_id, shop_customer_id AS customer_id, amount, paid_on, reverses_id,"
    " reason, created_at FROM shop_customer_payments"
)


@router.get("/payments")
def list_payments(
    request: Request, principal: CurrentShopUser, customer_id: UUID | None = None
) -> list[PaymentOut]:
    with shop_session(request, principal) as db:
        rows = db.execute(
            text(
                _PAYMENT
                + " WHERE (CAST(:customer AS uuid) IS NULL OR shop_customer_id = :customer)"
                " ORDER BY created_at DESC LIMIT 500"
            ),
            {"customer": customer_id},
        ).all()
    return [PaymentOut.model_validate(r, from_attributes=True) for r in rows]


@router.post("/payments", status_code=status.HTTP_201_CREATED)
def record_payment(body: PaymentIn, request: Request, principal: CurrentShopUser) -> PaymentOut:
    paid_on = _check_date(body.paid_on)
    with shop_session(request, principal) as db:
        branch_id = _write_branch(db, principal, body.branch_id)
        _ensure_customer(db, body.customer_id)
        payment_id = db.execute(
            text(
                "INSERT INTO shop_customer_payments (shop_id, branch_id, shop_customer_id,"
                " amount, paid_on) VALUES (:shop_id, :branch_id, :customer_id, :amount, :paid_on)"
                " RETURNING id"
            ),
            {
                "shop_id": principal.shop_id,
                "branch_id": branch_id,
                "customer_id": body.customer_id,
                "amount": body.amount,
                "paid_on": paid_on,
            },
        ).scalar_one()
        audit_shop_action(db, principal, "payment.recorded", "shop_customer_payment", payment_id)
        row = db.execute(text(_PAYMENT + " WHERE id = :id"), {"id": payment_id}).one()
    return PaymentOut.model_validate(row, from_attributes=True)


@router.post("/payments/{payment_id}/reverse", status_code=status.HTTP_201_CREATED)
def reverse_payment(
    payment_id: UUID, body: ReverseIn, request: Request, principal: CurrentShopUser
) -> PaymentOut:
    require_role(principal, "owner", "manager")
    try:
        with shop_session(request, principal) as db:
            original = db.execute(
                text("SELECT reverses_id FROM shop_customer_payments WHERE id = :id"),
                {"id": payment_id},
            ).one_or_none()
            if original is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "payment not found")
            if original.reverses_id is not None:
                raise HTTPException(status.HTTP_409_CONFLICT, "a reversal cannot be reversed")
            reversal_id = db.execute(
                text(
                    "INSERT INTO shop_customer_payments (reverses_id, reason, paid_on)"
                    " VALUES (:id, :reason, :today) RETURNING id"
                ),
                {"id": payment_id, "reason": body.reason, "today": today_ist()},
            ).scalar_one()
            audit_shop_action(
                db, principal, "payment.reversed", "shop_customer_payment", payment_id
            )
            row = db.execute(text(_PAYMENT + " WHERE id = :id"), {"id": reversal_id}).one()
    except IntegrityError as exc:
        if violated_constraint(exc) == "shop_customer_payments_reverses_key":
            raise HTTPException(
                status.HTTP_409_CONFLICT, "this payment is already reversed"
            ) from None
        raise
    return PaymentOut.model_validate(row, from_attributes=True)


# ---------------------------------------------------------------- udhaar list


class UdhaarOut(BaseModel):
    customer_id: UUID
    customer_name: str
    phone: str | None
    credit_given: Decimal
    repaid: Decimal
    balance: Decimal  # > 0 the customer owes the shop; < 0 paid in advance


@router.get("/udhaar")
def udhaar_list(
    request: Request, principal: CurrentShopUser, include_settled: bool = False
) -> list[UdhaarOut]:
    """Owner: whole shop. Manager/staff: their branch's sales and payments only (RLS)."""
    with shop_session(request, principal) as db:
        sales = [
            SaleRow(r.shop_customer_id, r.amount, r.paid_amount)
            for r in db.execute(
                text("SELECT shop_customer_id, amount, paid_amount FROM shop_sales")
            )
        ]
        payments = [
            PaymentRow(r.shop_customer_id, r.amount)
            for r in db.execute(text("SELECT shop_customer_id, amount FROM shop_customer_payments"))
        ]
        customers = {
            r.id: r
            for r in db.execute(text("SELECT id, display_name, phone_e164 FROM shop_customers"))
        }
    rows = [
        UdhaarOut(
            customer_id=u.customer_id,
            customer_name=customers[u.customer_id].display_name,
            phone=customers[u.customer_id].phone_e164,
            credit_given=u.credit_given,
            repaid=u.repaid,
            balance=u.balance,
        )
        for u in udhaar_by_customer(sales, payments).values()
        if include_settled or u.balance != 0
    ]
    return sorted(rows, key=lambda r: (-r.balance, r.customer_name))
