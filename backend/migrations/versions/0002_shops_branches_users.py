"""Shops, branches, shop users (roles), audit log — with row-level security.

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-30

Security model
- km_app (API/worker) only sees rows the RLS policies allow for the current transaction's
  context (app.actor, app.shop_id, app.branch_id, app.shop_role, app.shop_user_id).
- RLS is ENABLED but not FORCED: the table owner km_migrator bypasses it. The runtime never
  connects as km_migrator; it only owns the few SECURITY DEFINER functions below, which are
  the deliberate, reviewed crossing points (shop registration and login lookup).
- km_app gets no DELETE anywhere and UPDATE only on named columns. audit_log is append-only.
- Composite foreign key (branch_id, shop_id) -> branches(id, shop_id) means a user row can
  never point at another shop's branch, even if application code has a bug.
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

# Context helpers used repeatedly in policies.
IS_SHOP_USER = "app_actor() = 'shop_user'"
IS_OWNER = "app_shop_role() = 'owner'"
IS_MANAGER = "app_shop_role() = 'manager'"

DEFINER_FUNCTIONS = [
    "register_shop(text, text, text, text, text, text)",
    "auth_find_shop_user(text)",
    "auth_load_shop_user(uuid)",
]


def upgrade() -> None:
    op.execute(
        "CREATE FUNCTION app_shop_user_id() RETURNS uuid LANGUAGE sql STABLE"
        " AS $$ SELECT NULLIF(current_setting('app.shop_user_id', true), '')::uuid $$"
    )
    op.execute("REVOKE ALL ON FUNCTION app_shop_user_id() FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION app_shop_user_id() TO km_app")

    # ---------------------------------------------------------------- tables
    op.execute(r"""
        CREATE TABLE shops (
            id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            name               text NOT NULL CHECK (char_length(name) BETWEEN 2 AND 120),
            join_code          text NOT NULL CONSTRAINT shops_join_code_key UNIQUE
                                    CHECK (join_code ~ '^[A-Z0-9]{4,10}$'),
            wa_phone_number_id text,
            status             text NOT NULL DEFAULT 'active'
                                    CHECK (status IN ('active', 'suspended')),
            created_at         timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute(r"""
        CREATE TABLE branches (
            id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            shop_id    uuid NOT NULL REFERENCES shops (id),
            name       text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 120),
            town       text CHECK (char_length(town) <= 120),
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT branches_shop_name_key UNIQUE (shop_id, name),
            CONSTRAINT branches_id_shop_key UNIQUE (id, shop_id)
        )
    """)
    op.execute(r"""
        CREATE TABLE shop_users (
            id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            shop_id      uuid NOT NULL REFERENCES shops (id),
            branch_id    uuid,
            login        text NOT NULL CONSTRAINT shop_users_login_key UNIQUE
                              CHECK (login = lower(btrim(login))
                                     AND (login ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$'
                                          OR login ~ '^\+[1-9][0-9]{7,14}$')),
            display_name text NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 120),
            role         text NOT NULL CHECK (role IN ('owner', 'manager', 'staff')),
            is_active    boolean NOT NULL DEFAULT true,
            created_at   timestamptz NOT NULL DEFAULT now(),
            -- Owners cover the whole shop; managers and staff belong to exactly one branch.
            CONSTRAINT shop_users_branch_matches_role CHECK ((role = 'owner') = (branch_id IS NULL)),
            CONSTRAINT shop_users_branch_same_shop
                FOREIGN KEY (branch_id, shop_id) REFERENCES branches (id, shop_id)
        )
    """)
    op.execute("CREATE INDEX shop_users_shop_branch_idx ON shop_users (shop_id, branch_id)")
    op.execute(r"""
        CREATE TABLE audit_log (
            id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            at          timestamptz NOT NULL DEFAULT now(),
            actor_type  text NOT NULL CHECK (actor_type IN ('shop_user', 'farmer', 'system', 'admin')),
            actor_id    uuid,
            shop_id     uuid REFERENCES shops (id),
            action      text NOT NULL,
            entity      text NOT NULL,
            entity_id   uuid,
            reason      text,
            meta        jsonb NOT NULL DEFAULT '{}'::jsonb
        )
    """)
    op.execute("CREATE INDEX audit_log_shop_at_idx ON audit_log (shop_id, at)")

    # ---------------------------------------------------------------- grants (deny by default)
    op.execute("GRANT SELECT ON shops TO km_app")
    op.execute("GRANT UPDATE (name) ON shops TO km_app")
    op.execute("GRANT SELECT, INSERT ON branches TO km_app")
    op.execute("GRANT UPDATE (name, town) ON branches TO km_app")
    op.execute("GRANT SELECT, INSERT ON shop_users TO km_app")
    op.execute("GRANT UPDATE (display_name, role, branch_id, is_active) ON shop_users TO km_app")
    op.execute("GRANT SELECT, INSERT ON audit_log TO km_app")

    # ---------------------------------------------------------------- row-level security
    for table in ("shops", "branches", "shop_users", "audit_log"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")

    # shops: every user of the shop can read it; only the owner can rename it.
    op.execute(f"""
        CREATE POLICY shops_select ON shops FOR SELECT TO km_app
        USING ({IS_SHOP_USER} AND id = app_shop_id())
    """)
    op.execute(f"""
        CREATE POLICY shops_update ON shops FOR UPDATE TO km_app
        USING ({IS_SHOP_USER} AND {IS_OWNER} AND id = app_shop_id())
        WITH CHECK (id = app_shop_id())
    """)

    # branches: owner sees all branches of the shop; manager/staff only their own branch.
    op.execute(f"""
        CREATE POLICY branches_select ON branches FOR SELECT TO km_app
        USING ({IS_SHOP_USER} AND shop_id = app_shop_id()
               AND ({IS_OWNER} OR id = app_branch_id()))
    """)
    op.execute(f"""
        CREATE POLICY branches_insert ON branches FOR INSERT TO km_app
        WITH CHECK ({IS_SHOP_USER} AND {IS_OWNER} AND shop_id = app_shop_id())
    """)
    op.execute(f"""
        CREATE POLICY branches_update ON branches FOR UPDATE TO km_app
        USING ({IS_SHOP_USER} AND {IS_OWNER} AND shop_id = app_shop_id())
        WITH CHECK (shop_id = app_shop_id())
    """)

    # shop_users: owner sees everyone in the shop; manager sees their branch; staff see only
    # themselves. Owner may add/edit managers and staff; manager may add/edit staff of their
    # own branch only, and the new row must still be staff in that branch (no promotions).
    op.execute(f"""
        CREATE POLICY shop_users_select ON shop_users FOR SELECT TO km_app
        USING ({IS_SHOP_USER} AND shop_id = app_shop_id()
               AND ({IS_OWNER}
                    OR ({IS_MANAGER} AND branch_id = app_branch_id())
                    OR id = app_shop_user_id()))
    """)
    writable_user = f"""
        {IS_SHOP_USER} AND shop_id = app_shop_id()
        AND ({IS_OWNER}
             OR ({IS_MANAGER} AND role = 'staff' AND branch_id = app_branch_id()))
    """
    op.execute(f"""
        CREATE POLICY shop_users_insert ON shop_users FOR INSERT TO km_app
        WITH CHECK ({writable_user})
    """)
    op.execute(f"""
        CREATE POLICY shop_users_update ON shop_users FOR UPDATE TO km_app
        USING ({writable_user}) WITH CHECK ({writable_user})
    """)

    # audit_log: only the owner reads it; anyone writes rows for their own shop, as themselves.
    op.execute(f"""
        CREATE POLICY audit_log_select ON audit_log FOR SELECT TO km_app
        USING ({IS_SHOP_USER} AND {IS_OWNER} AND shop_id = app_shop_id())
    """)
    op.execute(f"""
        CREATE POLICY audit_log_insert ON audit_log FOR INSERT TO km_app
        WITH CHECK ({IS_SHOP_USER} AND shop_id = app_shop_id()
                    AND actor_type = 'shop_user' AND actor_id = app_shop_user_id())
    """)

    # ---------------------------------------------------------------- SECURITY DEFINER functions
    # Owned by km_migrator, so they bypass RLS. Each one does exactly one job, pins search_path
    # (so nobody can shadow a table name), and is executable only by km_app.
    op.execute("""
        CREATE FUNCTION register_shop(
            p_shop_name text, p_join_code text, p_branch_name text, p_branch_town text,
            p_owner_name text, p_owner_login text)
        RETURNS TABLE (new_shop_id uuid, new_branch_id uuid, new_owner_id uuid)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_shop uuid; v_branch uuid; v_owner uuid;
        BEGIN
            INSERT INTO shops (name, join_code) VALUES (p_shop_name, p_join_code)
                RETURNING id INTO v_shop;
            INSERT INTO branches (shop_id, name, town) VALUES (v_shop, p_branch_name, p_branch_town)
                RETURNING id INTO v_branch;
            INSERT INTO shop_users (shop_id, branch_id, login, display_name, role)
                VALUES (v_shop, NULL, p_owner_login, p_owner_name, 'owner')
                RETURNING id INTO v_owner;
            INSERT INTO audit_log (actor_type, shop_id, action, entity, entity_id)
                VALUES ('system', v_shop, 'shop.registered', 'shop', v_shop);
            RETURN QUERY SELECT v_shop, v_branch, v_owner;
        END
        $$
    """)
    # Login lookup happens before we know the shop, so it cannot go through RLS.
    # Returns only the user id, and only for an active user of an active shop.
    op.execute("""
        CREATE FUNCTION auth_find_shop_user(p_login text) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public
        AS $$
            SELECT u.id FROM shop_users u JOIN shops s ON s.id = u.shop_id
            WHERE u.login = lower(btrim(p_login)) AND u.is_active AND s.status = 'active'
        $$
    """)
    # Called on every authenticated request, so role changes and deactivation apply at once.
    op.execute("""
        CREATE FUNCTION auth_load_shop_user(p_user_id uuid)
        RETURNS TABLE (shop_id uuid, branch_id uuid, role text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public
        AS $$
            SELECT u.shop_id, u.branch_id, u.role FROM shop_users u JOIN shops s ON s.id = u.shop_id
            WHERE u.id = p_user_id AND u.is_active AND s.status = 'active'
        $$
    """)
    for fn in DEFINER_FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO km_app")


def downgrade() -> None:
    for fn in DEFINER_FUNCTIONS:
        op.execute(f"DROP FUNCTION {fn}")
    for table in ("audit_log", "shop_users", "branches", "shops"):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION app_shop_user_id()")
