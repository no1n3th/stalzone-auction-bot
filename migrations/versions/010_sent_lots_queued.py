"""Add queued_at column to sent_lots for two-phase claim confirmation.

Revision ID: 010_sent_lots_queued
Revises: 009_market_unique
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "010_sent_lots_queued"
down_revision: str | None = "009_market_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "sent_lots" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("sent_lots")}
    if "queued_at" not in cols:
        with op.batch_alter_table("sent_lots") as b:
            b.add_column(sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "sent_lots" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("sent_lots")}
    if "queued_at" in cols:
        with op.batch_alter_table("sent_lots") as b:
            b.drop_column("queued_at")
