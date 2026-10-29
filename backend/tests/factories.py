"""SAMPLE test data: fake shops and users, created through the same paths the app uses."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Engine, text
from sqlalchemy.orm import sessionmaker

from app import farmers
from app.db import RequestContext, apply_context
from app.money import line_amount
from tests.helpers import TEST_DOMAIN

# Made-up numbers for tests. Nothing is ever sent to them (WhatsApp is mocked in tests).
SAMPLE_PHONES = [f"+916000000{n:03d}" for n in range(1, 50)]


def farmer_ctx(farmer_id: UUID) -> RequestContext:
    return RequestContext(actor="farmer", farmer_id=farmer_id)


def as_ctx(engine: Engine, ctx: RequestContext, sql: str, **params: object):
    """Run one statement in its own transaction with the given RLS context; return rows."""
    with engine.begin() as conn:
        apply_context(conn, ctx)
        result = conn.execute(text(sql), params)
        return result.all() if result.returns_rows else []


def add_product(
    engine: Engine,
    ctx: RequestContext,
    name: str,
    *,
    price: str | None,
    unit: str = "bag",
    category: str = "fertilizer",
) -> UUID:
    """SAMPLE product. Prices in tests are made up, not market prices."""
    return as_ctx(
        engine,
        ctx,
        "INSERT INTO shop_products (shop_id, name, category, unit, default_unit_price)"
        " VALUES (app_shop_id(), :name, :category, :unit, :price) RETURNING id",
        name=name,
        category=category,
        unit=unit,
        price=price,
    )[0][0]


def record_sale(
    engine: Engine,
    ctx: RequestContext,
    *,
    branch_id: UUID,
    customer_id: UUID,
    product_id: UUID,
    qty: str,
    price: str,
    paid: str,
) -> UUID:
    return as_ctx(
        engine,
        ctx,
        "INSERT INTO shop_sales (shop_id, branch_id, shop_customer_id, product_id, quantity,"
        " unit_price, amount, paid_amount, sold_on)"
        " VALUES (app_shop_id(), :branch, :customer, :product, :qty, :price, :amount, :paid,"
        " current_date) RETURNING id",
        branch=branch_id,
        customer=customer_id,
        product=product_id,
        qty=qty,
        price=price,
        amount=line_amount(qty, price),
        paid=paid,
    )[0][0]


def seed_farmer(
    engine: Engine, phone: str, *, name: str = "Sample Farmer", accept_privacy: bool = True
) -> UUID:
    """A farmer who (by default) chose Marathi and accepted the privacy notice."""
    ref = farmers.find_or_create_farmer(engine, phone)
    with farmers.farmer_session(sessionmaker(engine), ref.id) as db:
        farmers.set_language(db, "mr")
        farmers.set_profile(db, name=name, village="Sample Village")
        if accept_privacy:
            farmers.accept_privacy_notice(db)
    return ref.id


@dataclass(frozen=True)
class SeededShop:
    label: str
    shop_id: UUID
    main_branch_id: UUID
    second_branch_id: UUID
    owner_id: UUID
    manager_id: UUID  # main branch
    staff_id: UUID  # main branch
    second_staff_id: UUID  # second branch

    def login(self, who: str) -> str:
        return f"{who}-{self.label}@{TEST_DOMAIN}"

    @property
    def owner(self) -> RequestContext:
        return RequestContext(
            actor="shop_user", shop_id=self.shop_id, shop_role="owner", shop_user_id=self.owner_id
        )

    @property
    def manager(self) -> RequestContext:
        return RequestContext(
            actor="shop_user",
            shop_id=self.shop_id,
            branch_id=self.main_branch_id,
            shop_role="manager",
            shop_user_id=self.manager_id,
        )

    @property
    def staff(self) -> RequestContext:
        return RequestContext(
            actor="shop_user",
            shop_id=self.shop_id,
            branch_id=self.main_branch_id,
            shop_role="staff",
            shop_user_id=self.staff_id,
        )


_ADD_USER = text(
    "INSERT INTO shop_users (shop_id, branch_id, login, display_name, role)"
    " VALUES (:shop_id, :branch_id, :login, :name, :role) RETURNING id"
)


def seed_shop(engine: Engine, label: str) -> SeededShop:
    """Shop '<label>' with branches Main + Second, an owner, a Main manager and staff,
    and one Second-branch staff member."""
    with engine.begin() as conn:
        reg = conn.execute(
            text("SELECT * FROM register_shop(:name, :code, 'Main', NULL, :owner, :login)"),
            {
                "name": f"Sample Shop {label.upper()}",
                "code": f"TEST{label.upper()}1",
                "owner": f"Sample Owner {label.upper()}",
                "login": f"owner-{label}@{TEST_DOMAIN}",
            },
        ).one()

    owner_ctx = RequestContext(
        actor="shop_user", shop_id=reg.new_shop_id, shop_role="owner", shop_user_id=reg.new_owner_id
    )
    with engine.begin() as conn:
        apply_context(conn, owner_ctx)
        second = conn.execute(
            text("INSERT INTO branches (shop_id, name) VALUES (:shop_id, 'Second') RETURNING id"),
            {"shop_id": reg.new_shop_id},
        ).scalar_one()

        def add(who: str, role: str, branch_id: UUID) -> UUID:
            return conn.execute(
                _ADD_USER,
                {
                    "shop_id": reg.new_shop_id,
                    "branch_id": branch_id,
                    "login": f"{who}-{label}@{TEST_DOMAIN}",
                    "name": f"Sample {who} {label.upper()}",
                    "role": role,
                },
            ).scalar_one()

        manager = add("manager", "manager", reg.new_branch_id)
        staff = add("staff", "staff", reg.new_branch_id)
        second_staff = add("staff2", "staff", second)

    return SeededShop(
        label=label,
        shop_id=reg.new_shop_id,
        main_branch_id=reg.new_branch_id,
        second_branch_id=second,
        owner_id=reg.new_owner_id,
        manager_id=manager,
        staff_id=staff,
        second_staff_id=second_staff,
    )
