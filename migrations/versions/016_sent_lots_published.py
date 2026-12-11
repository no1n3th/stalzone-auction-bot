"""Add published_at column to sent_lots for crash-safe publish tracking.

Revision ID: 016_sent_lots_published
Revises: 015_subscribe_rate_limit
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "016_sent_lots_published"
down_revision: str | None = "015_subscribe_rate_limit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "sent_lots" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("sent_lots")}
    if "published_at" not in cols:
        with op.batch_alter_table("sent_lots") as b:
            b.add_column(sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "sent_lots" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("sent_lots")}
    if "published_at" in cols:
        with op.batch_alter_table("sent_lots") as b:
            b.drop_column("published_at")
