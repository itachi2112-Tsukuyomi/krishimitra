"""Append-only audit trail. Never put phone numbers, logins, names or amounts in `meta`."""

import json
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth import ShopPrincipal

_INSERT = text(
    "INSERT INTO audit_log (actor_type, actor_id, shop_id, action, entity, entity_id, meta)"
    " VALUES ('shop_user', :actor_id, :shop_id, :action, :entity, :entity_id,"
    " CAST(:meta AS jsonb))"
)


_INSERT_FARMER = text(
    "INSERT INTO audit_log (actor_type, actor_id, shop_id, action, entity, entity_id, meta)"
    " VALUES ('farmer', app_farmer_id(), :shop_id, :action, :entity, :entity_id,"
    " CAST(:meta AS jsonb))"
)


def audit_farmer_action(
    db: Session,
    action: str,
    entity: str,
    entity_id: UUID | None,
    *,
    shop_id: UUID | None = None,
    meta: dict[str, str | bool] | None = None,
) -> None:
    """The actor is always the farmer in the current RLS context (cannot be spoofed)."""
    db.execute(
        _INSERT_FARMER,
        {
            "shop_id": shop_id,
            "action": action,
            "entity": entity,
            "entity_id": entity_id,
            "meta": json.dumps(meta or {}),
        },
    )


def audit_shop_action(
    db: Session,
    principal: ShopPrincipal,
    action: str,
    entity: str,
    entity_id: UUID,
    meta: dict[str, str | bool] | None = None,
) -> None:
    db.execute(
        _INSERT,
        {
            "actor_id": principal.user_id,
            "shop_id": principal.shop_id,
            "action": action,
            "entity": entity,
            "entity_id": entity_id,
            "meta": json.dumps(meta or {}),
        },
    )
