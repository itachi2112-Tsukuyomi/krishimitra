"""Farmers, shop customers, consent, farms, plots, crop seasons — with row-level security.

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-30

Ownership
- Farmer-owned rows (farmers, farms, plots, crop_seasons, farmer_shop_consents) are visible
  only to that farmer (app.actor = 'farmer', app.farmer_id).
- shop_customers is shop-owned: the shop's own customer list. Shops never read `farmers`.
- A shop's owner/managers may READ a farmer's crop seasons only while the farmer's
  'season_summary' consent for that shop is active. Staff never can. 'purchase_link' consent
  (receive sale messages) reveals nothing.

Rules the database enforces (not just the app)
- No farm, plot, season, consent or shop link before the farmer accepts the privacy notice.
- A farmer can grant consent only to a shop they joined (via its join code).
- Revoking consent is one-way; re-granting creates a new row (full history kept).
- Consent and privacy timestamps are always server time; clients cannot backdate them.
- Composite foreign keys keep a plot inside the farmer's own farm and a season on the
  farmer's own plot.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

IS_FARMER = "app_actor() = 'farmer'"
IS_SHOP_USER = "app_actor() = 'shop_user'"
OWN_FARMER_ROW = f"{IS_FARMER} AND farmer_id = app_farmer_id()"
CAN_RECORD = f"{OWN_FARMER_ROW} AND farmer_has_privacy_consent()"

DEFINER_FUNCTIONS = ["farmer_find_or_create(text)", "farmer_join_shop(text)"]
HELPER_FUNCTIONS = ["farmer_has_privacy_consent()", "shop_has_farmer_consent(uuid, text)"]


def upgrade() -> None:
    # ---------------------------------------------------------------- tables
    op.execute(r"""
        CREATE TABLE farmers (
            id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            phone_e164             text NOT NULL CONSTRAINT farmers_phone_key UNIQUE
                                        CHECK (phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
            name                   text CHECK (char_length(name) BETWEEN 1 AND 120),
            village                text CHECK (char_length(village) BETWEEN 1 AND 120),
            preferred_language     text CHECK (preferred_language IN ('mr', 'hi')),
            privacy_notice_version text,
            privacy_consented_at   timestamptz,
            joined_via_shop_id     uuid REFERENCES shops (id),
            created_at             timestamptz NOT NULL DEFAULT now(),
            CHECK (privacy_consented_at IS NULL OR privacy_notice_version IS NOT NULL)
        )
    """)
    op.execute(r"""
        CREATE TABLE shop_customers (
            id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            shop_id      uuid NOT NULL REFERENCES shops (id),
            farmer_id    uuid REFERENCES farmers (id),
            display_name text NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 120),
            phone_e164   text CHECK (phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
            created_at   timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute(
        "CREATE UNIQUE INDEX shop_customers_shop_farmer_key ON shop_customers (shop_id, farmer_id)"
        " WHERE farmer_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX shop_customers_shop_phone_key ON shop_customers (shop_id, phone_e164)"
        " WHERE phone_e164 IS NOT NULL"
    )
    op.execute("CREATE INDEX shop_customers_farmer_idx ON shop_customers (farmer_id)")

    op.execute("""
        CREATE TABLE farmer_shop_consents (
            id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            farmer_id              uuid NOT NULL REFERENCES farmers (id),
            shop_id                uuid NOT NULL REFERENCES shops (id),
            scope                  text NOT NULL CHECK (scope IN ('purchase_link', 'season_summary')),
            granted_at             timestamptz NOT NULL DEFAULT now(),
            granted_via_message_id text,
            revoked_at             timestamptz,
            CHECK (revoked_at IS NULL OR revoked_at >= granted_at)
        )
    """)
    op.execute(
        "CREATE UNIQUE INDEX farmer_shop_consents_active_key"
        " ON farmer_shop_consents (farmer_id, shop_id, scope) WHERE revoked_at IS NULL"
    )

    op.execute("""
        CREATE TABLE farms (
            id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            farmer_id  uuid NOT NULL REFERENCES farmers (id),
            name       text CHECK (char_length(name) BETWEEN 1 AND 120),
            village    text CHECK (char_length(village) BETWEEN 1 AND 120),
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT farms_id_farmer_key UNIQUE (id, farmer_id)
        )
    """)
    op.execute("""
        CREATE TABLE plots (
            id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            farmer_id  uuid NOT NULL REFERENCES farmers (id),
            farm_id    uuid,
            name       text CHECK (char_length(name) BETWEEN 1 AND 120),
            area_acres numeric(9, 3) CHECK (area_acres > 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT plots_id_farmer_key UNIQUE (id, farmer_id),
            CONSTRAINT plots_farm_same_farmer
                FOREIGN KEY (farm_id, farmer_id) REFERENCES farms (id, farmer_id)
        )
    """)
    op.execute("""
        CREATE TABLE crop_seasons (
            id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            farmer_id  uuid NOT NULL REFERENCES farmers (id),
            plot_id    uuid,
            crop       text NOT NULL CHECK (char_length(crop) BETWEEN 1 AND 60),
            season     text NOT NULL CHECK (season IN ('kharif', 'rabi', 'summer')),
            year       integer NOT NULL CHECK (year BETWEEN 2000 AND 2100),
            area_acres numeric(9, 3) CHECK (area_acres > 0),
            status     text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'closed')),
            created_at timestamptz NOT NULL DEFAULT now(),
            closed_at  timestamptz,
            CONSTRAINT crop_seasons_id_farmer_key UNIQUE (id, farmer_id),
            CONSTRAINT crop_seasons_plot_same_farmer
                FOREIGN KEY (plot_id, farmer_id) REFERENCES plots (id, farmer_id),
            CHECK ((status = 'closed') = (closed_at IS NOT NULL))
        )
    """)
    # One season per crop + season + year (+ plot, when given) for a farmer.
    op.execute("""
        CREATE UNIQUE INDEX crop_seasons_unique_key ON crop_seasons
            (farmer_id, lower(crop), season, year,
             COALESCE(plot_id, '00000000-0000-0000-0000-000000000000'::uuid))
    """)

    # ---------------------------------------------------------------- helper functions (invoker)
    # Run with the caller's rights, so they are themselves subject to RLS.
    op.execute("""
        CREATE FUNCTION farmer_has_privacy_consent() RETURNS boolean
        LANGUAGE sql STABLE SET search_path = pg_catalog, public
        AS $$
            SELECT COALESCE(
                (SELECT privacy_consented_at IS NOT NULL FROM farmers WHERE id = app_farmer_id()),
                false)
        $$
    """)
    op.execute("""
        CREATE FUNCTION shop_has_farmer_consent(p_farmer_id uuid, p_scope text) RETURNS boolean
        LANGUAGE sql STABLE SET search_path = pg_catalog, public
        AS $$
            SELECT EXISTS (
                SELECT 1 FROM farmer_shop_consents c
                WHERE c.farmer_id = p_farmer_id AND c.shop_id = app_shop_id()
                  AND c.scope = p_scope AND c.revoked_at IS NULL)
        $$
    """)

    # ---------------------------------------------------------------- server-side timestamps
    op.execute("""
        CREATE FUNCTION consent_revocation_is_final() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public
        AS $$
        BEGIN
            IF OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL THEN
                RAISE EXCEPTION 'consent revocation is final; grant a new consent instead'
                    USING ERRCODE = 'check_violation';
            END IF;
            NEW.revoked_at := now();
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER farmer_shop_consents_revoke_once
        BEFORE UPDATE ON farmer_shop_consents
        FOR EACH ROW EXECUTE FUNCTION consent_revocation_is_final()
    """)
    op.execute("""
        CREATE FUNCTION privacy_consent_server_time() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, public
        AS $$
        BEGIN
            IF NEW.privacy_consented_at IS NOT NULL
               AND NEW.privacy_consented_at IS DISTINCT FROM OLD.privacy_consented_at THEN
                NEW.privacy_consented_at := now();
            END IF;
            RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER farmers_privacy_consent_server_time
        BEFORE UPDATE ON farmers
        FOR EACH ROW EXECUTE FUNCTION privacy_consent_server_time()
    """)

    # ---------------------------------------------------------------- grants (deny by default)
    op.execute("GRANT SELECT ON farmers TO km_app")
    op.execute(
        "GRANT UPDATE (name, village, preferred_language, privacy_notice_version,"
        " privacy_consented_at) ON farmers TO km_app"
    )
    op.execute("GRANT SELECT ON shop_customers TO km_app")
    op.execute("GRANT INSERT (shop_id, display_name, phone_e164) ON shop_customers TO km_app")
    op.execute("GRANT UPDATE (display_name) ON shop_customers TO km_app")
    op.execute("GRANT SELECT ON farmer_shop_consents TO km_app")
    op.execute(
        "GRANT INSERT (farmer_id, shop_id, scope, granted_via_message_id)"
        " ON farmer_shop_consents TO km_app"
    )
    op.execute("GRANT UPDATE (revoked_at) ON farmer_shop_consents TO km_app")
    op.execute("GRANT SELECT ON farms, plots, crop_seasons TO km_app")
    op.execute("GRANT INSERT (farmer_id, name, village) ON farms TO km_app")
    op.execute("GRANT UPDATE (name, village) ON farms TO km_app")
    op.execute("GRANT INSERT (farmer_id, farm_id, name, area_acres) ON plots TO km_app")
    op.execute("GRANT UPDATE (farm_id, name, area_acres) ON plots TO km_app")
    op.execute(
        "GRANT INSERT (farmer_id, plot_id, crop, season, year, area_acres) ON crop_seasons TO km_app"
    )
    op.execute(
        "GRANT UPDATE (plot_id, crop, area_acres, status, closed_at) ON crop_seasons TO km_app"
    )
    for fn in HELPER_FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO km_app")

    # ---------------------------------------------------------------- row-level security
    for table in (
        "farmers",
        "shop_customers",
        "farmer_shop_consents",
        "farms",
        "plots",
        "crop_seasons",
    ):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")

    # farmers: only the farmer themselves. (Shops use shop_customers instead.)
    op.execute(f"""
        CREATE POLICY farmers_self ON farmers FOR SELECT TO km_app
        USING ({IS_FARMER} AND id = app_farmer_id())
    """)
    op.execute(f"""
        CREATE POLICY farmers_self_update ON farmers FOR UPDATE TO km_app
        USING ({IS_FARMER} AND id = app_farmer_id()) WITH CHECK (id = app_farmer_id())
    """)

    # shop_customers: the shop's own list; a farmer can see their own links (to list "my shops").
    op.execute(f"""
        CREATE POLICY shop_customers_select ON shop_customers FOR SELECT TO km_app
        USING (({IS_SHOP_USER} AND shop_id = app_shop_id())
               OR ({IS_FARMER} AND farmer_id = app_farmer_id()))
    """)
    op.execute(f"""
        CREATE POLICY shop_customers_insert ON shop_customers FOR INSERT TO km_app
        WITH CHECK ({IS_SHOP_USER} AND shop_id = app_shop_id())
    """)
    op.execute(f"""
        CREATE POLICY shop_customers_update ON shop_customers FOR UPDATE TO km_app
        USING ({IS_SHOP_USER} AND shop_id = app_shop_id()) WITH CHECK (shop_id = app_shop_id())
    """)

    # shops: a farmer may read the shops they joined (name for messages, "my shops" list).
    op.execute(f"""
        CREATE POLICY shops_select_linked_farmer ON shops FOR SELECT TO km_app
        USING ({IS_FARMER} AND EXISTS (
            SELECT 1 FROM shop_customers sc
            WHERE sc.shop_id = shops.id AND sc.farmer_id = app_farmer_id()))
    """)

    # farmer_shop_consents: both sides can see them; only the farmer grants or revokes.
    op.execute(f"""
        CREATE POLICY consents_select ON farmer_shop_consents FOR SELECT TO km_app
        USING (({OWN_FARMER_ROW}) OR ({IS_SHOP_USER} AND shop_id = app_shop_id()))
    """)
    op.execute(f"""
        CREATE POLICY consents_insert ON farmer_shop_consents FOR INSERT TO km_app
        WITH CHECK ({CAN_RECORD} AND EXISTS (
            SELECT 1 FROM shop_customers sc
            WHERE sc.shop_id = farmer_shop_consents.shop_id AND sc.farmer_id = app_farmer_id()))
    """)
    op.execute(f"""
        CREATE POLICY consents_revoke ON farmer_shop_consents FOR UPDATE TO km_app
        USING ({OWN_FARMER_ROW}) WITH CHECK ({OWN_FARMER_ROW})
    """)

    # farms / plots / crop_seasons: the farmer's own records, only after privacy consent.
    for table in ("farms", "plots", "crop_seasons"):
        op.execute(f"""
            CREATE POLICY {table}_owner_select ON {table} FOR SELECT TO km_app
            USING ({OWN_FARMER_ROW})
        """)
        op.execute(f"""
            CREATE POLICY {table}_owner_insert ON {table} FOR INSERT TO km_app
            WITH CHECK ({CAN_RECORD})
        """)
        op.execute(f"""
            CREATE POLICY {table}_owner_update ON {table} FOR UPDATE TO km_app
            USING ({OWN_FARMER_ROW}) WITH CHECK ({CAN_RECORD})
        """)
    # A shop sees a farmer's seasons only with active 'season_summary' consent, and only its
    # owner or managers do — staff record sales and never read farm records.
    op.execute(f"""
        CREATE POLICY crop_seasons_consented_shop ON crop_seasons FOR SELECT TO km_app
        USING ({IS_SHOP_USER} AND app_shop_role() IN ('owner', 'manager')
               AND shop_has_farmer_consent(farmer_id, 'season_summary'))
    """)

    # audit_log: farmers may also append rows about themselves (consent changes, joins).
    op.execute("DROP POLICY audit_log_insert ON audit_log")
    op.execute(f"""
        CREATE POLICY audit_log_insert ON audit_log FOR INSERT TO km_app
        WITH CHECK (
            ({IS_SHOP_USER} AND shop_id = app_shop_id()
             AND actor_type = 'shop_user' AND actor_id = app_shop_user_id())
            OR
            ({IS_FARMER} AND actor_type = 'farmer' AND actor_id = app_farmer_id()
             AND (shop_id IS NULL OR EXISTS (
                 SELECT 1 FROM shop_customers sc
                 WHERE sc.shop_id = audit_log.shop_id AND sc.farmer_id = app_farmer_id()))))
    """)

    # ---------------------------------------------------------------- SECURITY DEFINER functions
    # The WhatsApp webhook knows only a phone number. This returns (or creates) the farmer id.
    op.execute("""
        CREATE FUNCTION farmer_find_or_create(p_phone text)
        RETURNS TABLE (out_farmer_id uuid, out_created boolean, out_language text)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_id uuid; v_lang text;
        BEGIN
            INSERT INTO farmers (phone_e164) VALUES (p_phone)
                ON CONFLICT ON CONSTRAINT farmers_phone_key DO NOTHING
                RETURNING id INTO v_id;
            IF v_id IS NOT NULL THEN
                RETURN QUERY SELECT v_id, true, NULL::text;
                RETURN;
            END IF;
            SELECT f.id, f.preferred_language INTO v_id, v_lang
                FROM farmers f WHERE f.phone_e164 = p_phone;
            RETURN QUERY SELECT v_id, false, v_lang;
        END
        $$
    """)
    # The farmer sends "JOIN <code>". Links them to the shop's customer list (re-using a
    # walk-in entry with the same phone if the shop had one). Needs the farmer context and
    # an accepted privacy notice, because it shares the farmer's name and phone with the shop.
    op.execute("""
        CREATE FUNCTION farmer_join_shop(p_join_code text)
        RETURNS TABLE (out_shop_id uuid, out_shop_name text, out_customer_id uuid,
                       out_newly_linked boolean)
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_farmer uuid := app_farmer_id();
            v_phone text; v_name text; v_consented timestamptz;
            v_shop uuid; v_shop_name text; v_customer uuid;
        BEGIN
            IF app_actor() IS DISTINCT FROM 'farmer' OR v_farmer IS NULL THEN
                RAISE EXCEPTION 'farmer context required' USING ERRCODE = 'insufficient_privilege';
            END IF;
            SELECT f.phone_e164, f.name, f.privacy_consented_at INTO v_phone, v_name, v_consented
                FROM farmers f WHERE f.id = v_farmer;
            IF v_consented IS NULL THEN
                RAISE EXCEPTION 'privacy notice not accepted' USING ERRCODE = 'insufficient_privilege';
            END IF;

            SELECT s.id, s.name INTO v_shop, v_shop_name FROM shops s
                WHERE s.join_code = upper(btrim(p_join_code)) AND s.status = 'active';
            IF v_shop IS NULL THEN
                RETURN;  -- unknown or suspended shop: no rows
            END IF;

            SELECT sc.id INTO v_customer FROM shop_customers sc
                WHERE sc.shop_id = v_shop AND sc.farmer_id = v_farmer;
            IF v_customer IS NOT NULL THEN
                RETURN QUERY SELECT v_shop, v_shop_name, v_customer, false;
                RETURN;
            END IF;

            UPDATE shop_customers sc SET farmer_id = v_farmer
                WHERE sc.shop_id = v_shop AND sc.phone_e164 = v_phone AND sc.farmer_id IS NULL
                RETURNING sc.id INTO v_customer;
            IF v_customer IS NULL THEN
                INSERT INTO shop_customers (shop_id, farmer_id, display_name, phone_e164)
                    VALUES (v_shop, v_farmer, COALESCE(v_name, 'WhatsApp farmer'), v_phone)
                    RETURNING id INTO v_customer;
            END IF;
            UPDATE farmers f SET joined_via_shop_id = v_shop
                WHERE f.id = v_farmer AND f.joined_via_shop_id IS NULL;
            INSERT INTO audit_log (actor_type, actor_id, shop_id, action, entity, entity_id)
                VALUES ('farmer', v_farmer, v_shop, 'farmer.joined_shop', 'shop_customer', v_customer);
            RETURN QUERY SELECT v_shop, v_shop_name, v_customer, true;
        END
        $$
    """)
    for fn in DEFINER_FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn} TO km_app")


def downgrade() -> None:
    for fn in DEFINER_FUNCTIONS:
        op.execute(f"DROP FUNCTION {fn}")
    op.execute("DROP POLICY audit_log_insert ON audit_log")
    op.execute("""
        CREATE POLICY audit_log_insert ON audit_log FOR INSERT TO km_app
        WITH CHECK (app_actor() = 'shop_user' AND shop_id = app_shop_id()
                    AND actor_type = 'shop_user' AND actor_id = app_shop_user_id())
    """)
    op.execute("DROP POLICY shops_select_linked_farmer ON shops")
    for table in ("crop_seasons", "plots", "farms", "farmer_shop_consents", "shop_customers"):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP TABLE farmers")
    for fn in [
        *HELPER_FUNCTIONS,
        "consent_revocation_is_final()",
        "privacy_consent_server_time()",
    ]:
        op.execute(f"DROP FUNCTION {fn}")
