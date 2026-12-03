"""Add CHECK constraints on auction_history numeric bounds."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "006_history_check_constraints"
down_revision = "005_sync_notifications_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "auction_history" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_check_constraints("auction_history")}
    checks = [
        ("ck_history_price_range", "price > 0 AND price <= 10000000000"),
        ("ck_history_amount_pos", "amount >= 1"),
        ("ck_history_quality_range", "quality >= 0 AND quality <= 5"),
        ("ck_history_upgrade_range", "upgrade >= 0 AND upgrade <= 15"),
    ]
    with op.batch_alter_table("auction_history") as batch:
        for name, expr in checks:
            if name not in existing:
                batch.create_check_constraint(name, expr)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "auction_history" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_check_constraints("auction_history")}
    with op.batch_alter_table("auction_history") as batch:
        for name in (
            "ck_history_price_range",
            "ck_history_amount_pos",
            "ck_history_quality_range",
            "ck_history_upgrade_range",
        ):
            if name in existing:
                batch.drop_constraint(name, type_="check")
