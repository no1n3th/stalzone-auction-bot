"""Add CHECK constraints on auction_history numeric bounds."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "006_history_check_constraints"
down_revision = "005_sync_notifications_index"
branch_labels = None
depends_on = None

_TABLE = "auction_history"
_CHECKS = [
    ("ck_history_price_range", "price > 0 AND price <= 10000000000"),
    ("ck_history_amount_pos", "amount >= 1"),
    ("ck_history_quality_range", "quality >= 0 AND quality <= 5"),
    ("ck_history_upgrade_range", "upgrade >= 0 AND upgrade <= 15"),
]


def _resolved_name(raw: str) -> str:
    """Actual DB name after the metadata naming convention is applied (DB-34).

    Resolved through the migration context's ``target_metadata`` naming convention,
    so this file needs no ORM import. Falls back to the raw name when no convention is set.
    """
    md = op.get_context().opts.get("target_metadata")
    convention = getattr(md, "naming_convention", None) or {}
    pattern = convention.get("ck")
    if pattern:
        return pattern % {"table_name": _TABLE, "constraint_name": raw}
    return raw


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if _TABLE not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_check_constraints(_TABLE)}
    with op.batch_alter_table(_TABLE) as batch:
        for raw, expr in _CHECKS:
            # Idempotent against both raw and convention-prefixed names (DB-34).
            if raw not in existing and _resolved_name(raw) not in existing:
                batch.create_check_constraint(raw, expr)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if _TABLE not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_check_constraints(_TABLE)}
    with op.batch_alter_table(_TABLE) as batch:
        for raw, _expr in _CHECKS:
            # Drop what upgrade actually created (convention-prefixed), matching
            # both raw and resolved names so downgrade is not a no-op (DB-34).
            if raw in existing or _resolved_name(raw) in existing:
                batch.drop_constraint(raw, type_="check")
