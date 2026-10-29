"""Shop products, shop sales, udhaar repayments, farmer expenses — with row-level security.

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-30

Money rules the database enforces
- Money is numeric(14, 2); quantities numeric(12, 3). Never floating point.
- amount = round(quantity × unit price, 2) is a CHECK constraint, so a wrong total cannot be
  stored even by buggy code. (Python computes it the same way: ROUND_HALF_UP.)
- Financial rows are append-only: km_app has no UPDATE or DELETE on them. A correction is a
  reversal row (negated values, reverses_id → original, at most one per original) plus a new row.
  Reversal rows are filled from the original by a trigger, so they always negate it exactly.
- A shop sale and the farmer's expense are separate rows linked by farm_expenses.shop_sale_id.
  The linked expense is copied from the sale by a trigger: the farmer can accept or decline a
  shop's sale, but cannot change its amount.

Visibility
- Shop rows: owner sees the whole shop; manager/staff their branch. Only owner/manager reverse.
- A farmer sees a shop's sale only if they joined that shop AND their 'purchase_link' consent
  is active. Revoking it hides future sales; expenses already accepted stay theirs.
- Shops cannot read farm_expenses at all yet (the consented season summary arrives in Step 5).
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

IS_FARMER = "app_actor() = 'farmer'"
IS_SHOP_USER = "app_actor() = 'shop_user'"
IS_OWNER_OR_MANAGER = "app_shop_role() IN ('owner', 'manager')"
OWN_FARMER_ROW = f"{IS_FARMER} AND farmer_id = app_farmer_id()"
CAN_RECORD = f"{OWN_FARMER_ROW} AND farmer_has_privacy_consent()"
SHOP_BRANCH_ROW = (
    f"{IS_SHOP_USER} AND shop_id = app_shop_id()"
    " AND (app_shop_role() = 'owner' OR branch_id = app_branch_id())"
)

TABLES = [
    "shop_products",
    "shop_sales",
    "shop_customer_payments",
    "farm_expenses",
    "shop_sale_declines",
]
TRIGGER_FUNCTIONS = [
    "shop_sales_fill()",
    "shop_customer_payments_fill()",
    "farm_expenses_fill()",
]


def upgrade() -> None:
    # Targets for composite foreign keys ("this row's customer belongs to this row's shop").
    op.execute(
        "ALTER TABLE shop_customers ADD CONSTRAINT shop_customers_id_shop_key UNIQUE (id, shop_id)"
    )

    # ---------------------------------------------------------------- tables
    op.execute("""
        CREATE TABLE shop_products (
            id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            shop_id            uuid NOT NULL REFERENCES shops (id),
            name               text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 120),
            category           text NOT NULL
                                    CHECK (category IN ('seed', 'fertilizer', 'pesticide', 'other')),
            unit               text NOT NULL CHECK (unit IN
                                    ('bag', 'kg', 'gram', 'litre', 'ml', 'packet', 'bottle', 'piece')),
            unit_weight_kg     numeric(10, 3) CHECK (unit_weight_kg > 0),
            default_unit_price numeric(12, 2) CHECK (default_unit_price >= 0),
            is_active          boolean NOT NULL DEFAULT true,
            created_at         timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT shop_products_shop_name_key UNIQUE (shop_id, name),
            CONSTRAINT shop_products_id_shop_key UNIQUE (id, shop_id)
        )
    """)
    op.execute("""
        CREATE TABLE shop_sales (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            shop_id          uuid NOT NULL REFERENCES shops (id),
            branch_id        uuid NOT NULL,
            shop_customer_id uuid NOT NULL,
            product_id       uuid NOT NULL,
            product_name     text NOT NULL,  -- snapshot at sale time
            category         text NOT NULL,  -- snapshot
            unit             text NOT NULL,  -- snapshot
            quantity         numeric(12, 3) NOT NULL,
            unit_price       numeric(12, 2) NOT NULL CHECK (unit_price >= 0),
            amount           numeric(14, 2) NOT NULL,
            paid_amount      numeric(14, 2) NOT NULL,
            sold_on          date NOT NULL,
            recorded_by      uuid NOT NULL REFERENCES shop_users (id),
            reverses_id      uuid CONSTRAINT shop_sales_reverses_key UNIQUE REFERENCES shop_sales (id),
            reason           text CHECK (char_length(reason) BETWEEN 3 AND 300),
            created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT shop_sales_branch_same_shop
                FOREIGN KEY (branch_id, shop_id) REFERENCES branches (id, shop_id),
            CONSTRAINT shop_sales_customer_same_shop
                FOREIGN KEY (shop_customer_id, shop_id) REFERENCES shop_customers (id, shop_id),
            CONSTRAINT shop_sales_product_same_shop
                FOREIGN KEY (product_id, shop_id) REFERENCES shop_products (id, shop_id),
            CONSTRAINT shop_sales_amount_is_quantity_times_price
                CHECK (amount = round(quantity * unit_price, 2)),
            CONSTRAINT shop_sales_sign_rules CHECK (
                (reverses_id IS NULL AND quantity > 0
                    AND paid_amount >= 0 AND paid_amount <= amount AND reason IS NULL)
                OR
                (reverses_id IS NOT NULL AND quantity < 0
                    AND paid_amount <= 0 AND paid_amount >= amount AND reason IS NOT NULL))
        )
    """)
    op.execute("CREATE INDEX shop_sales_customer_idx ON shop_sales (shop_customer_id)")
    op.execute(
        "CREATE INDEX shop_sales_shop_branch_idx ON shop_sales (shop_id, branch_id, sold_on)"
    )

    op.execute("""
        CREATE TABLE shop_customer_payments (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            shop_id          uuid NOT NULL REFERENCES shops (id),
            branch_id        uuid NOT NULL,
            shop_customer_id uuid NOT NULL,
            amount           numeric(14, 2) NOT NULL,
            paid_on          date NOT NULL,
            recorded_by      uuid NOT NULL REFERENCES shop_users (id),
            reverses_id      uuid CONSTRAINT shop_customer_payments_reverses_key UNIQUE
                                  REFERENCES shop_customer_payments (id),
            reason           text CHECK (char_length(reason) BETWEEN 3 AND 300),
            created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT shop_customer_payments_branch_same_shop
                FOREIGN KEY (branch_id, shop_id) REFERENCES branches (id, shop_id),
            CONSTRAINT shop_customer_payments_customer_same_shop
                FOREIGN KEY (shop_customer_id, shop_id) REFERENCES shop_customers (id, shop_id),
            CONSTRAINT shop_customer_payments_sign_rules CHECK (
                (reverses_id IS NULL AND amount > 0 AND reason IS NULL)
                OR (reverses_id IS NOT NULL AND amount < 0 AND reason IS NOT NULL))
        )
    """)
    op.execute(
        "CREATE INDEX shop_customer_payments_customer_idx"
        " ON shop_customer_payments (shop_customer_id)"
    )

    op.execute("""
        CREATE TABLE farm_expenses (
            id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            farmer_id        uuid NOT NULL REFERENCES farmers (id),
            season_id        uuid NOT NULL,
            category         text NOT NULL CHECK (category IN ('seed', 'fertilizer', 'pesticide',
                                  'labour', 'machinery', 'irrigation', 'transport', 'other')),
            item             text NOT NULL CHECK (char_length(item) BETWEEN 1 AND 120),
            quantity         numeric(12, 3),
            unit             text CHECK (char_length(unit) BETWEEN 1 AND 20),
            rate             numeric(12, 2) CHECK (rate >= 0),
            amount           numeric(14, 2) NOT NULL,
            paid_at_purchase numeric(14, 2) NOT NULL,
            supplier_shop_id uuid REFERENCES shops (id),
            supplier_name    text CHECK (char_length(supplier_name) BETWEEN 1 AND 120),
            spent_on         date NOT NULL,
            source           text NOT NULL DEFAULT 'manual'
                                  CHECK (source IN ('manual', 'shop_sale', 'ai_draft')),
            shop_sale_id     uuid CONSTRAINT farm_expenses_shop_sale_key UNIQUE
                                  REFERENCES shop_sales (id),
            reverses_id      uuid CONSTRAINT farm_expenses_reverses_key UNIQUE
                                  REFERENCES farm_expenses (id),
            created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT farm_expenses_season_same_farmer
                FOREIGN KEY (season_id, farmer_id) REFERENCES crop_seasons (id, farmer_id),
            CONSTRAINT farm_expenses_amount_is_quantity_times_rate
                CHECK (quantity IS NULL OR rate IS NULL OR amount = round(quantity * rate, 2)),
            CONSTRAINT farm_expenses_sign_rules CHECK (
                (reverses_id IS NULL AND amount >= 0 AND (quantity IS NULL OR quantity > 0)
                    AND paid_at_purchase >= 0 AND paid_at_purchase <= amount)
                OR
                (reverses_id IS NOT NULL AND amount <= 0 AND (quantity IS NULL OR quantity < 0)
                    AND paid_at_purchase <= 0 AND paid_at_purchase >= amount)),
            -- Money still owed must be owed to someone.
            CONSTRAINT farm_expenses_credit_needs_supplier CHECK (
                paid_at_purchase = amount
                OR supplier_shop_id IS NOT NULL OR supplier_name IS NOT NULL),
            CONSTRAINT farm_expenses_one_supplier CHECK (
                supplier_shop_id IS NULL OR supplier_name IS NULL),
            CONSTRAINT farm_expenses_shop_sale_source CHECK (
                (shop_sale_id IS NULL OR source = 'shop_sale')
                AND (source <> 'shop_sale' OR shop_sale_id IS NOT NULL OR reverses_id IS NOT NULL))
        )
    """)
    op.execute(
        "CREATE INDEX farm_expenses_farmer_season_idx ON farm_expenses (farmer_id, season_id)"
    )

    op.execute("""
        CREATE TABLE shop_sale_declines (
            id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            farmer_id    uuid NOT NULL REFERENCES farmers (id),
            shop_sale_id uuid NOT NULL CONSTRAINT shop_sale_declines_sale_key UNIQUE
                              REFERENCES shop_sales (id),
            declined_at  timestamptz NOT NULL DEFAULT now()
        )
    """)

    # ---------------------------------------------------------------- triggers (run as the caller,
    # so every SELECT inside them is itself limited by RLS)
    op.execute("""
        CREATE FUNCTION shop_sales_fill() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public
        AS $$
        DECLARE
            p shop_products%ROWTYPE;
            o shop_sales%ROWTYPE;
        BEGIN
            NEW.recorded_by := app_shop_user_id();
            IF NEW.reverses_id IS NULL THEN
                SELECT * INTO p FROM shop_products
                    WHERE id = NEW.product_id AND shop_id = NEW.shop_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'unknown product' USING ERRCODE = 'foreign_key_violation';
                END IF;
                IF NOT p.is_active THEN
                    RAISE EXCEPTION 'product is not active' USING ERRCODE = 'check_violation';
                END IF;
                NEW.product_name := p.name;
                NEW.category := p.category;
                NEW.unit := p.unit;
            ELSE
                SELECT * INTO o FROM shop_sales WHERE id = NEW.reverses_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'sale to reverse not found' USING ERRCODE = 'foreign_key_violation';
                END IF;
                IF o.reverses_id IS NOT NULL THEN
                    RAISE EXCEPTION 'a reversal cannot be reversed' USING ERRCODE = 'check_violation';
                END IF;
                NEW.shop_id := o.shop_id;
                NEW.branch_id := o.branch_id;
                NEW.shop_customer_id := o.shop_customer_id;
                NEW.product_id := o.product_id;
                NEW.product_name := o.product_name;
                NEW.category := o.category;
                NEW.unit := o.unit;
                NEW.unit_price := o.unit_price;
                NEW.quantity := -o.quantity;
                NEW.amount := -o.amount;
                NEW.paid_amount := -o.paid_amount;
            END IF;
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION shop_customer_payments_fill() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public
        AS $$
        DECLARE
            o shop_customer_payments%ROWTYPE;
        BEGIN
            NEW.recorded_by := app_shop_user_id();
            IF NEW.reverses_id IS NOT NULL THEN
                SELECT * INTO o FROM shop_customer_payments WHERE id = NEW.reverses_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'payment to reverse not found' USING ERRCODE = 'foreign_key_violation';
                END IF;
                IF o.reverses_id IS NOT NULL THEN
                    RAISE EXCEPTION 'a reversal cannot be reversed' USING ERRCODE = 'check_violation';
                END IF;
                NEW.shop_id := o.shop_id;
                NEW.branch_id := o.branch_id;
                NEW.shop_customer_id := o.shop_customer_id;
                NEW.amount := -o.amount;
            END IF;
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE FUNCTION farm_expenses_fill() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public
        AS $$
        DECLARE
            s shop_sales%ROWTYPE;
            o farm_expenses%ROWTYPE;
        BEGIN
            IF NEW.shop_sale_id IS NOT NULL THEN
                -- Accepting a shop's sale: copy it exactly. RLS decides if the farmer may see it.
                SELECT * INTO s FROM shop_sales WHERE id = NEW.shop_sale_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'shop sale is not available to this farmer'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                NEW.category := s.category;
                NEW.item := s.product_name;
                NEW.quantity := s.quantity;
                NEW.unit := s.unit;
                NEW.rate := s.unit_price;
                NEW.amount := s.amount;
                NEW.paid_at_purchase := s.paid_amount;
                NEW.supplier_shop_id := s.shop_id;
                NEW.supplier_name := NULL;
                NEW.spent_on := s.sold_on;
                NEW.source := 'shop_sale';
                NEW.reverses_id := NULL;
                IF s.reverses_id IS NOT NULL THEN
                    -- The shop cancelled a sale the farmer had accepted: reverse that expense.
                    SELECT * INTO o FROM farm_expenses WHERE shop_sale_id = s.reverses_id;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'the original purchase is not in your records'
                            USING ERRCODE = 'check_violation';
                    END IF;
                    NEW.reverses_id := o.id;
                    NEW.season_id := o.season_id;
                END IF;
            ELSIF NEW.reverses_id IS NOT NULL THEN
                -- The farmer corrects their own entry: negate the original exactly.
                SELECT * INTO o FROM farm_expenses WHERE id = NEW.reverses_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'expense to reverse not found'
                        USING ERRCODE = 'foreign_key_violation';
                END IF;
                IF o.reverses_id IS NOT NULL THEN
                    RAISE EXCEPTION 'a reversal cannot be reversed' USING ERRCODE = 'check_violation';
                END IF;
                NEW.season_id := o.season_id;
                NEW.category := o.category;
                NEW.item := o.item;
                NEW.quantity := -o.quantity;
                NEW.unit := o.unit;
                NEW.rate := o.rate;
                NEW.amount := -o.amount;
                NEW.paid_at_purchase := -o.paid_at_purchase;
                NEW.supplier_shop_id := o.supplier_shop_id;
                NEW.supplier_name := o.supplier_name;
                NEW.source := o.source;
            ELSE
                -- Manual entries name their supplier; a shop link only ever comes from a shop sale.
                NEW.supplier_shop_id := NULL;
            END IF;
            RETURN NEW;
        END
        $$
    """)
    for table, fn in [
        ("shop_sales", "shop_sales_fill"),
        ("shop_customer_payments", "shop_customer_payments_fill"),
        ("farm_expenses", "farm_expenses_fill"),
    ]:
        op.execute(
            f"CREATE TRIGGER {table}_fill BEFORE INSERT ON {table}"
            f" FOR EACH ROW EXECUTE FUNCTION {fn}()"
        )

    # ---------------------------------------------------------------- grants (deny by default)
    op.execute("GRANT SELECT ON shop_products TO km_app")
    op.execute(
        "GRANT INSERT (shop_id, name, category, unit, unit_weight_kg, default_unit_price)"
        " ON shop_products TO km_app"
    )
    op.execute(
        "GRANT UPDATE (unit_weight_kg, default_unit_price, is_active) ON shop_products TO km_app"
    )
    op.execute("GRANT SELECT ON shop_sales TO km_app")
    op.execute(
        "GRANT INSERT (shop_id, branch_id, shop_customer_id, product_id, quantity, unit_price,"
        " amount, paid_amount, sold_on, reverses_id, reason) ON shop_sales TO km_app"
    )
    op.execute("GRANT SELECT ON shop_customer_payments TO km_app")
    op.execute(
        "GRANT INSERT (shop_id, branch_id, shop_customer_id, amount, paid_on, reverses_id, reason)"
        " ON shop_customer_payments TO km_app"
    )
    op.execute("GRANT SELECT ON farm_expenses TO km_app")
    op.execute(
        "GRANT INSERT (farmer_id, season_id, category, item, quantity, unit, rate, amount,"
        " paid_at_purchase, supplier_name, spent_on, source, shop_sale_id, reverses_id)"
        " ON farm_expenses TO km_app"
    )
    op.execute("GRANT SELECT ON shop_sale_declines TO km_app")
    op.execute("GRANT INSERT (farmer_id, shop_sale_id) ON shop_sale_declines TO km_app")

    # ---------------------------------------------------------------- row-level security
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")

    # Products: every user of the shop reads them; owner/manager maintain them.
    op.execute(f"""
        CREATE POLICY shop_products_select ON shop_products FOR SELECT TO km_app
        USING ({IS_SHOP_USER} AND shop_id = app_shop_id())
    """)
    for action, clause in [("insert", "WITH CHECK"), ("update", "USING")]:
        extra = " WITH CHECK (shop_id = app_shop_id())" if action == "update" else ""
        op.execute(f"""
            CREATE POLICY shop_products_{action} ON shop_products FOR {action.upper()} TO km_app
            {clause} ({IS_SHOP_USER} AND {IS_OWNER_OR_MANAGER} AND shop_id = app_shop_id()){extra}
        """)

    # Sales and repayments: branch-scoped like branches; reversals only by owner/manager.
    for table in ("shop_sales", "shop_customer_payments"):
        op.execute(f"""
            CREATE POLICY {table}_select ON {table} FOR SELECT TO km_app
            USING ({SHOP_BRANCH_ROW})
        """)
        op.execute(f"""
            CREATE POLICY {table}_insert ON {table} FOR INSERT TO km_app
            WITH CHECK ({SHOP_BRANCH_ROW} AND (reverses_id IS NULL OR {IS_OWNER_OR_MANAGER}))
        """)

    # A farmer sees their own purchases from a shop they joined, while 'purchase_link' is on.
    op.execute(f"""
        CREATE POLICY shop_sales_farmer_select ON shop_sales FOR SELECT TO km_app
        USING ({IS_FARMER}
               AND EXISTS (SELECT 1 FROM shop_customers sc
                           WHERE sc.id = shop_sales.shop_customer_id
                             AND sc.farmer_id = app_farmer_id())
               AND EXISTS (SELECT 1 FROM farmer_shop_consents c
                           WHERE c.farmer_id = app_farmer_id() AND c.shop_id = shop_sales.shop_id
                             AND c.scope = 'purchase_link' AND c.revoked_at IS NULL))
    """)

    # Farmer expenses: the farmer's own, only after the privacy notice. Shops: none (yet).
    op.execute(f"""
        CREATE POLICY farm_expenses_owner_select ON farm_expenses FOR SELECT TO km_app
        USING ({OWN_FARMER_ROW})
    """)
    op.execute(f"""
        CREATE POLICY farm_expenses_owner_insert ON farm_expenses FOR INSERT TO km_app
        WITH CHECK ({CAN_RECORD})
    """)

    # Declines: the farmer's own, only for sales they can see and have not accepted.
    op.execute(f"""
        CREATE POLICY shop_sale_declines_owner_select ON shop_sale_declines FOR SELECT TO km_app
        USING ({OWN_FARMER_ROW})
    """)
    op.execute(f"""
        CREATE POLICY shop_sale_declines_owner_insert ON shop_sale_declines FOR INSERT TO km_app
        WITH CHECK ({OWN_FARMER_ROW}
                    AND EXISTS (SELECT 1 FROM shop_sales s WHERE s.id = shop_sale_id)
                    AND NOT EXISTS (SELECT 1 FROM farm_expenses e
                                    WHERE e.shop_sale_id = shop_sale_declines.shop_sale_id))
    """)


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE {table}")
    for fn in TRIGGER_FUNCTIONS:
        op.execute(f"DROP FUNCTION {fn}")
    op.execute("ALTER TABLE shop_customers DROP CONSTRAINT shop_customers_id_shop_key")
