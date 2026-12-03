"""Align notifications.item_id index state with ORM metadata."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "005_sync_notifications_index"
down_revision = "004_history_natural_key"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "notifications" in insp.get_table_names():
        idxs = {i["name"] for i in insp.get_indexes("notifications")}
        if "ix_notifications_item_id" in idxs:
            op.drop_index("ix_notifications_item_id", table_name="notifications")


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "notifications" in insp.get_table_names():
        idxs = {i["name"] for i in insp.get_indexes("notifications")}
        if "ix_notifications_item_id" not in idxs:
            op.create_index("ix_notifications_item_id", "notifications", ["item_id"])
