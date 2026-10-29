"""Baseline: request-context functions used by row-level security policies.

Revision ID: 0001
Revises:
Create Date: 2026-10-30

The API/worker set app.actor, app.shop_id, app.branch_id, app.shop_role and app.farmer_id per
transaction (see app/db.py). These functions read them back for RLS policies (Step 2).
A missing or empty setting returns NULL, and NULL never equals a real id, so policies fail closed.
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TEXT_SETTINGS = {"app_actor": "app.actor", "app_shop_role": "app.shop_role"}
UUID_SETTINGS = {
    "app_shop_id": "app.shop_id",
    "app_branch_id": "app.branch_id",
    "app_farmer_id": "app.farmer_id",
}


def upgrade() -> None:
    for fn, setting in TEXT_SETTINGS.items():
        op.execute(
            f"CREATE FUNCTION {fn}() RETURNS text LANGUAGE sql STABLE"
            f" AS $$ SELECT NULLIF(current_setting('{setting}', true), '') $$"
        )
    for fn, setting in UUID_SETTINGS.items():
        op.execute(
            f"CREATE FUNCTION {fn}() RETURNS uuid LANGUAGE sql STABLE"
            f" AS $$ SELECT NULLIF(current_setting('{setting}', true), '')::uuid $$"
        )
    for fn in [*TEXT_SETTINGS, *UUID_SETTINGS]:
        op.execute(f"REVOKE ALL ON FUNCTION {fn}() FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {fn}() TO km_app")

    # The API's readiness check compares the DB revision with the code's latest migration.
    op.execute("GRANT SELECT ON alembic_version TO km_app")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON alembic_version FROM km_app")
    for fn in [*TEXT_SETTINGS, *UUID_SETTINGS]:
        op.execute(f"DROP FUNCTION {fn}()")
