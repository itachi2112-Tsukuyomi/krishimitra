"""A shop's customers, and what each farmer has chosen to share with the shop.

Customers appear here when a farmer joins via the shop's code (linked), or when staff add a
walk-in customer by hand (not linked until that farmer joins). Farm records are readable only
with the farmer's active 'season_summary' consent — enforced by RLS, checked here first so
the shop gets a clear 403 instead of an empty list.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import AfterValidator, BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.audit import audit_shop_action
from app.auth import CurrentShopUser, require_role, shop_session
from app.phones import normalize_phone
from app.shops import Name, violated_constraint

router = APIRouter(prefix="/api/customers", tags=["customers"])

Phone = Annotated[str, StringConstraints(max_length=32), AfterValidator(normalize_phone)]


class CustomerIn(BaseModel):
    display_name: Name
    phone: Phone | None = None


class CustomerOut(BaseModel):
    id: UUID
    display_name: str
    phone: str | None
    linked: bool  # has joined KrishiMitra through this shop's code
    purchase_link: bool  # farmer agreed to receive this shop's sales on WhatsApp
    season_summary: bool  # farmer agreed to share season records with this shop


class SeasonOut(BaseModel):
    id: UUID
    crop: str
    season: str
    year: int
    area_acres: Decimal | None
    status: str
    created_at: datetime


_CUSTOMERS = """
    SELECT c.id, c.display_name, c.phone_e164 AS phone, c.farmer_id IS NOT NULL AS linked,
           c.farmer_id IS NOT NULL AND shop_has_farmer_consent(c.farmer_id, 'purchase_link')
               AS purchase_link,
           c.farmer_id IS NOT NULL AND shop_has_farmer_consent(c.farmer_id, 'season_summary')
               AS season_summary
    FROM shop_customers c
"""


@router.get("")
def list_customers(request: Request, principal: CurrentShopUser) -> list[CustomerOut]:
    with shop_session(request, principal) as db:
        rows = db.execute(text(_CUSTOMERS + " ORDER BY c.display_name")).all()
    return [CustomerOut.model_validate(row, from_attributes=True) for row in rows]


@router.post("", status_code=status.HTTP_201_CREATED)
def add_walk_in_customer(
    body: CustomerIn, request: Request, principal: CurrentShopUser
) -> CustomerOut:
    """Any shop user may add a customer. No WhatsApp message is ever sent to a number typed
    here; messages go only to farmers who joined the shop themselves."""
    try:
        with shop_session(request, principal) as db:
            customer_id = db.execute(
                text(
                    "INSERT INTO shop_customers (shop_id, display_name, phone_e164)"
                    " VALUES (:shop_id, :name, :phone) RETURNING id"
                ),
                {"shop_id": principal.shop_id, "name": body.display_name, "phone": body.phone},
            ).scalar_one()
            audit_shop_action(db, principal, "customer.added", "shop_customer", customer_id)
            row = db.execute(text(_CUSTOMERS + " WHERE c.id = :id"), {"id": customer_id}).one()
    except IntegrityError as exc:
        if violated_constraint(exc) == "shop_customers_shop_phone_key":
            raise HTTPException(
                status.HTTP_409_CONFLICT, "a customer with this phone number exists"
            ) from None
        raise
    return CustomerOut.model_validate(row, from_attributes=True)


@router.get("/{customer_id}/seasons")
def customer_seasons(
    customer_id: UUID, request: Request, principal: CurrentShopUser
) -> list[SeasonOut]:
    require_role(principal, "owner", "manager")  # staff record sales; they never read farm records
    with shop_session(request, principal) as db:
        customer = db.execute(
            text(
                "SELECT farmer_id,"
                " farmer_id IS NOT NULL AND shop_has_farmer_consent(farmer_id, 'season_summary')"
                " AS allowed FROM shop_customers WHERE id = :id"
            ),
            {"id": customer_id},
        ).one_or_none()
        if customer is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "customer not found")
        if not customer.allowed:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "this farmer has not shared season records with you"
            )
        rows = db.execute(
            text(
                "SELECT id, crop, season, year, area_acres, status, created_at FROM crop_seasons"
                " WHERE farmer_id = :farmer_id ORDER BY year DESC, season, crop"
            ),
            {"farmer_id": customer.farmer_id},
        ).all()
        audit_shop_action(
            db,
            principal,
            "farmer_records.viewed",
            "shop_customer",
            customer_id,
            {"what": "seasons"},
        )
    return [SeasonOut.model_validate(row, from_attributes=True) for row in rows]
