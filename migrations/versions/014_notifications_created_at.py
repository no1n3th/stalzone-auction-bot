"""Add index on notifications.created_at for fast retention cleanup (F-17).

Revision ID: 014_notifications_created_at
Revises: 013_drop_guard
Create Date: 2026-12-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "014_notifications_created_at"
down_revision: str | None = "013_drop_guard"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "notifications" not in insp.get_table_names():
        return
    idxs = {i["name"] for i in insp.get_indexes("notifications")}
    if "ix_notifications_created_at" not in idxs:
        op.create_index("ix_notifications_created_at", "notifications", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "notifications" not in insp.get_table_names():
        return
    idxs = {i["name"] for i in insp.get_indexes("notifications")}
    if "ix_notifications_created_at" in idxs:
        op.drop_index("ix_notifications_created_at", table_name="notifications")
