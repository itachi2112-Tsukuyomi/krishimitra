"""Shop registration, branches and staff.

Every endpoint checks the role in Python first (clear error messages), and the database
enforces the same rules again through row-level security (defence in depth). Queries never
filter by shop_id themselves — RLS does that — so a forgotten WHERE clause cannot leak data.
"""

import secrets
import string
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import audit_shop_action
from app.auth import CurrentShopUser, Login, require_role, shop_session

router = APIRouter(prefix="/api", tags=["shops"])

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
ShopName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=120)]
StaffRole = Literal["manager", "staff"]

JOIN_CODE_ATTEMPTS = 8


def violated_constraint(exc: IntegrityError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def make_join_code(shop_name: str, *, long: bool = False) -> str:
    """e.g. 'Shivam Seeds' -> 'SHIV42'. Non-Latin names (शिवम) get random letters instead."""
    prefix = "".join(ch for ch in shop_name.upper() if ch in string.ascii_uppercase)[:4]
    while len(prefix) < 4:
        prefix += secrets.choice(string.ascii_uppercase)
    digits = 4 if long else 2
    return prefix + f"{secrets.randbelow(10**digits):0{digits}d}"


# ---------------------------------------------------------------- registration


class ShopRegistration(BaseModel):
    shop_name: ShopName
    branch_name: Name = "Main"
    branch_town: Name | None = None
    owner_name: Name
    owner_login: Login


class ShopRegistered(BaseModel):
    shop_id: UUID
    join_code: str
    branch_id: UUID
    owner_id: UUID


@router.post("/shops/register", status_code=status.HTTP_201_CREATED)
def register_shop(body: ShopRegistration, request: Request) -> ShopRegistered:
    """Open registration (prototype). Creates shop + first branch + owner in one transaction."""
    for attempt in range(JOIN_CODE_ATTEMPTS):
        join_code = make_join_code(body.shop_name, long=attempt >= JOIN_CODE_ATTEMPTS // 2)
        try:
            with request.app.state.engine.begin() as conn:
                row = conn.execute(
                    text(
                        "SELECT new_shop_id, new_branch_id, new_owner_id"
                        " FROM register_shop(:shop, :code, :branch, :town, :owner, :login)"
                    ),
                    {
                        "shop": body.shop_name,
                        "code": join_code,
                        "branch": body.branch_name,
                        "town": body.branch_town,
                        "owner": body.owner_name,
                        "login": body.owner_login,
                    },
                ).one()
        except IntegrityError as exc:
            constraint = violated_constraint(exc)
            if constraint == "shops_join_code_key":
                continue
            if constraint == "shop_users_login_key":
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "this login is already registered"
                ) from None
            raise
        return ShopRegistered(
            shop_id=row.new_shop_id,
            join_code=join_code,
            branch_id=row.new_branch_id,
            owner_id=row.new_owner_id,
        )
    raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "could not allocate a join code")


# ---------------------------------------------------------------- me


class Me(BaseModel):
    user_id: UUID
    display_name: str
    role: str
    branch_id: UUID | None
    shop_id: UUID
    shop_name: str
    join_code: str


@router.get("/me")
def me(request: Request, principal: CurrentShopUser) -> Me:
    with shop_session(request, principal) as db:
        row = db.execute(
            text(
                "SELECT u.display_name, s.name AS shop_name, s.join_code"
                " FROM shop_users u JOIN shops s ON s.id = u.shop_id WHERE u.id = :id"
            ),
            {"id": principal.user_id},
        ).one()
    return Me(
        user_id=principal.user_id,
        display_name=row.display_name,
        role=principal.role,
        branch_id=principal.branch_id,
        shop_id=principal.shop_id,
        shop_name=row.shop_name,
        join_code=row.join_code,
    )


# ---------------------------------------------------------------- branches


class BranchIn(BaseModel):
    name: Name
    town: Name | None = None


class BranchOut(BaseModel):
    id: UUID
    name: str
    town: str | None


@router.get("/branches")
def list_branches(request: Request, principal: CurrentShopUser) -> list[BranchOut]:
    with shop_session(request, principal) as db:
        rows = db.execute(text("SELECT id, name, town FROM branches ORDER BY name")).all()
    return [BranchOut.model_validate(row, from_attributes=True) for row in rows]


@router.post("/branches", status_code=status.HTTP_201_CREATED)
def create_branch(body: BranchIn, request: Request, principal: CurrentShopUser) -> BranchOut:
    require_role(principal, "owner")
    try:
        with shop_session(request, principal) as db:
            row = db.execute(
                text(
                    "INSERT INTO branches (shop_id, name, town) VALUES (:shop_id, :name, :town)"
                    " RETURNING id, name, town"
                ),
                {"shop_id": principal.shop_id, "name": body.name, "town": body.town},
            ).one()
            audit_shop_action(db, principal, "branch.created", "branch", row.id)
    except IntegrityError as exc:
        if violated_constraint(exc) == "branches_shop_name_key":
            raise HTTPException(
                status.HTTP_409_CONFLICT, "a branch with this name exists"
            ) from None
        raise
    return BranchOut.model_validate(row, from_attributes=True)


# ---------------------------------------------------------------- staff


class StaffIn(BaseModel):
    display_name: Name
    login: Login
    role: StaffRole
    branch_id: UUID


class StaffPatch(BaseModel):
    is_active: bool | None = None
    role: StaffRole | None = None
    branch_id: UUID | None = None


class StaffOut(BaseModel):
    id: UUID
    display_name: str
    login: str
    role: str
    branch_id: UUID | None
    is_active: bool


def _ensure_branch_visible(db: Session, branch_id: UUID) -> None:
    found = db.execute(text("SELECT 1 FROM branches WHERE id = :id"), {"id": branch_id}).first()
    if found is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "unknown branch")


@router.get("/staff")
def list_staff(request: Request, principal: CurrentShopUser) -> list[StaffOut]:
    with shop_session(request, principal) as db:
        rows = db.execute(
            text(
                "SELECT id, display_name, login, role, branch_id, is_active"
                " FROM shop_users ORDER BY role, display_name"
            )
        ).all()
    return [StaffOut.model_validate(row, from_attributes=True) for row in rows]


@router.post("/staff", status_code=status.HTTP_201_CREATED)
def create_staff(body: StaffIn, request: Request, principal: CurrentShopUser) -> StaffOut:
    require_role(principal, "owner", "manager")
    if principal.role == "manager" and (
        body.role != "staff" or body.branch_id != principal.branch_id
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "managers can only add staff to their branch"
        )
    try:
        with shop_session(request, principal) as db:
            _ensure_branch_visible(db, body.branch_id)
            row = db.execute(
                text(
                    "INSERT INTO shop_users (shop_id, branch_id, login, display_name, role)"
                    " VALUES (:shop_id, :branch_id, :login, :display_name, :role)"
                    " RETURNING id, display_name, login, role, branch_id, is_active"
                ),
                {
                    "shop_id": principal.shop_id,
                    "branch_id": body.branch_id,
                    "login": body.login,
                    "display_name": body.display_name,
                    "role": body.role,
                },
            ).one()
            audit_shop_action(
                db, principal, "shop_user.created", "shop_user", row.id, {"role": body.role}
            )
    except IntegrityError as exc:
        if violated_constraint(exc) == "shop_users_login_key":
            raise HTTPException(
                status.HTTP_409_CONFLICT, "this login is already registered"
            ) from None
        raise
    return StaffOut.model_validate(row, from_attributes=True)


@router.patch("/staff/{user_id}")
def update_staff(
    user_id: UUID, body: StaffPatch, request: Request, principal: CurrentShopUser
) -> StaffOut:
    require_role(principal, "owner", "manager")
    if user_id == principal.user_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "you cannot change your own account")
    if principal.role == "manager" and (body.role is not None or body.branch_id is not None):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "managers can only activate/deactivate staff"
        )

    with shop_session(request, principal) as db:
        target = db.execute(
            text("SELECT role FROM shop_users WHERE id = :id"), {"id": user_id}
        ).one_or_none()
        if target is None:  # other shop, other branch, or does not exist — all look the same
            raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
        if target.role == "owner":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "owners cannot be changed here")
        if principal.role == "manager" and target.role != "staff":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "managers can only change staff")
        if body.branch_id is not None:
            _ensure_branch_visible(db, body.branch_id)
        row = db.execute(
            text(
                "UPDATE shop_users SET"
                " is_active = COALESCE(:is_active, is_active),"
                " role = COALESCE(:role, role),"
                " branch_id = COALESCE(:branch_id, branch_id)"
                " WHERE id = :id RETURNING id, display_name, login, role, branch_id, is_active"
            ),
            {"id": user_id, **body.model_dump()},
        ).one()
        audit_shop_action(
            db,
            principal,
            "shop_user.updated",
            "shop_user",
            user_id,
            {k: str(v) for k, v in body.model_dump(exclude_none=True).items()},
        )
    return StaffOut.model_validate(row, from_attributes=True)
