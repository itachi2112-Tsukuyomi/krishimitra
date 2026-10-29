"""Farmer-side operations, used by the WhatsApp bot (Step 6).

Every function except find_or_create_farmer() takes a Session opened with farmer_session(),
so row-level security limits it to that one farmer. Nothing here takes a farmer_id argument
for data access: the farmer is always whoever the transaction context says.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.audit import audit_farmer_action
from app.db import RequestContext, session_scope
from app.phones import normalize_phone
from app.units import AreaUnit, to_acres

PRIVACY_NOTICE_VERSION = "2026-10-30-draft"

Language = Literal["mr", "hi"]
ConsentScope = Literal["purchase_link", "season_summary"]
SeasonName = Literal["kharif", "rabi", "summer"]


@dataclass(frozen=True)
class FarmerRef:
    id: UUID
    created: bool
    language: Language | None


def find_or_create_farmer(engine: Engine, phone: str) -> FarmerRef:
    """The only lookup by phone number. Runs before we know who the farmer is."""
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT out_farmer_id, out_created, out_language FROM farmer_find_or_create(:p)"),
            {"p": normalize_phone(phone)},
        ).one()
    return FarmerRef(id=row.out_farmer_id, created=row.out_created, language=row.out_language)


@contextmanager
def farmer_session(factory: sessionmaker[Session], farmer_id: UUID) -> Iterator[Session]:
    with session_scope(factory, RequestContext(actor="farmer", farmer_id=farmer_id)) as session:
        yield session


# ---------------------------------------------------------------- profile and privacy


def set_language(db: Session, language: Language) -> None:
    db.execute(
        text("UPDATE farmers SET preferred_language = :lang WHERE id = app_farmer_id()"),
        {"lang": language},
    )


def set_profile(db: Session, *, name: str | None = None, village: str | None = None) -> None:
    db.execute(
        text(
            "UPDATE farmers SET name = COALESCE(:name, name), village = COALESCE(:village, village)"
            " WHERE id = app_farmer_id()"
        ),
        {"name": name.strip() if name else None, "village": village.strip() if village else None},
    )


def accept_privacy_notice(db: Session, version: str = PRIVACY_NOTICE_VERSION) -> None:
    # The value of privacy_consented_at is replaced by server time in a trigger.
    db.execute(
        text(
            "UPDATE farmers SET privacy_notice_version = :v, privacy_consented_at = now()"
            " WHERE id = app_farmer_id()"
        ),
        {"v": version},
    )
    audit_farmer_action(db, "farmer.privacy_accepted", "farmer", None, meta={"version": version})


def withdraw_privacy_consent(db: Session) -> None:
    """Stops all new records and revokes every shop's access. (Erasure of existing data is a
    separate, later feature.)"""
    db.execute(text("UPDATE farmer_shop_consents SET revoked_at = now() WHERE revoked_at IS NULL"))
    db.execute(text("UPDATE farmers SET privacy_consented_at = NULL WHERE id = app_farmer_id()"))
    audit_farmer_action(db, "farmer.privacy_withdrawn", "farmer", None)


@dataclass(frozen=True)
class FarmerProfile:
    name: str | None
    village: str | None
    language: Language | None
    privacy_accepted: bool


def get_profile(db: Session) -> FarmerProfile:
    row = db.execute(
        text(
            "SELECT name, village, preferred_language, privacy_consented_at IS NOT NULL AS ok"
            " FROM farmers WHERE id = app_farmer_id()"
        )
    ).one()
    return FarmerProfile(row.name, row.village, row.preferred_language, row.ok)


# ---------------------------------------------------------------- shops and consent


@dataclass(frozen=True)
class JoinedShop:
    shop_id: UUID
    shop_name: str
    customer_id: UUID
    newly_linked: bool


def join_shop(db: Session, join_code: str) -> JoinedShop | None:
    """None when the code is unknown or the shop is suspended."""
    row = db.execute(
        text(
            "SELECT out_shop_id, out_shop_name, out_customer_id, out_newly_linked"
            " FROM farmer_join_shop(:code)"
        ),
        {"code": join_code},
    ).one_or_none()
    if row is None:
        return None
    return JoinedShop(row.out_shop_id, row.out_shop_name, row.out_customer_id, row.out_newly_linked)


def grant_shop_consent(
    db: Session, shop_id: UUID, scope: ConsentScope, via_message_id: str | None = None
) -> bool:
    """True if newly granted, False if it was already active."""
    granted = db.execute(
        text(
            "INSERT INTO farmer_shop_consents (farmer_id, shop_id, scope, granted_via_message_id)"
            " VALUES (app_farmer_id(), :shop_id, :scope, :msg)"
            " ON CONFLICT (farmer_id, shop_id, scope) WHERE revoked_at IS NULL DO NOTHING"
            " RETURNING id"
        ),
        {"shop_id": shop_id, "scope": scope, "msg": via_message_id},
    ).scalar_one_or_none()
    if granted is not None:
        audit_farmer_action(
            db, "consent.granted", "consent", granted, shop_id=shop_id, meta={"scope": scope}
        )
    return granted is not None


def revoke_shop_consent(db: Session, shop_id: UUID, scope: ConsentScope | None = None) -> int:
    """Revokes one scope, or every scope for that shop when scope is None. Returns the count."""
    revoked = db.execute(
        text(
            "UPDATE farmer_shop_consents SET revoked_at = now()"
            " WHERE shop_id = :shop_id AND revoked_at IS NULL"
            " AND (CAST(:scope AS text) IS NULL OR scope = :scope)"
            " RETURNING id, scope"
        ),
        {"shop_id": shop_id, "scope": scope},
    ).all()
    for consent_id, revoked_scope in revoked:
        audit_farmer_action(
            db,
            "consent.revoked",
            "consent",
            consent_id,
            shop_id=shop_id,
            meta={"scope": revoked_scope},
        )
    return len(revoked)


@dataclass(frozen=True)
class ShopAccess:
    shop_id: UUID
    shop_name: str
    scope: ConsentScope
    granted_at: datetime


def list_shop_access(db: Session) -> list[ShopAccess]:
    """For the 'परवानगी / अनुमति' command: which shops can currently do what."""
    rows = db.execute(
        text(
            "SELECT c.shop_id, s.name, c.scope, c.granted_at"
            " FROM farmer_shop_consents c JOIN shops s ON s.id = c.shop_id"
            " WHERE c.revoked_at IS NULL ORDER BY s.name, c.scope"
        )
    ).all()
    return [ShopAccess(*row) for row in rows]


# ---------------------------------------------------------------- farms, plots, seasons


def add_farm(db: Session, *, name: str | None = None, village: str | None = None) -> UUID:
    return db.execute(
        text(
            "INSERT INTO farms (farmer_id, name, village) VALUES (app_farmer_id(), :name, :village)"
            " RETURNING id"
        ),
        {"name": name, "village": village},
    ).scalar_one()


def add_plot(
    db: Session,
    *,
    area: Decimal | int | str | None = None,
    unit: AreaUnit = "acre",
    name: str | None = None,
    farm_id: UUID | None = None,
) -> UUID:
    return db.execute(
        text(
            "INSERT INTO plots (farmer_id, farm_id, name, area_acres)"
            " VALUES (app_farmer_id(), :farm_id, :name, :area) RETURNING id"
        ),
        {
            "farm_id": farm_id,
            "name": name,
            "area": to_acres(area, unit) if area is not None else None,
        },
    ).scalar_one()


@dataclass(frozen=True)
class Season:
    id: UUID
    crop: str
    season: SeasonName
    year: int
    area_acres: Decimal | None
    status: str


def start_season(
    db: Session,
    *,
    crop: str,
    season: SeasonName,
    year: int,
    area: Decimal | int | str | None = None,
    unit: AreaUnit = "acre",
    plot_id: UUID | None = None,
) -> UUID:
    return db.execute(
        text(
            "INSERT INTO crop_seasons (farmer_id, plot_id, crop, season, year, area_acres)"
            " VALUES (app_farmer_id(), :plot_id, :crop, :season, :year, :area) RETURNING id"
        ),
        {
            "plot_id": plot_id,
            "crop": " ".join(crop.split()),
            "season": season,
            "year": year,
            "area": to_acres(area, unit) if area is not None else None,
        },
    ).scalar_one()


def list_seasons(db: Session, *, active_only: bool = True) -> list[Season]:
    rows = db.execute(
        text(
            "SELECT id, crop, season, year, area_acres, status FROM crop_seasons"
            " WHERE (:all OR status = 'active') ORDER BY year DESC, season, crop"
        ),
        {"all": not active_only},
    ).all()
    return [Season(*row) for row in rows]


def close_season(db: Session, season_id: UUID) -> bool:
    closed = db.execute(
        text(
            "UPDATE crop_seasons SET status = 'closed', closed_at = now()"
            " WHERE id = :id AND status = 'active' RETURNING id"
        ),
        {"id": season_id},
    ).scalar_one_or_none()
    return closed is not None
