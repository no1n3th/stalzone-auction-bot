"""Add nullable dead_at timestamp to dlq.

Revision ID: 012_dlq_dead_at
Revises: 011_drop_unused
Create Date: 2026-12-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "012_dlq_dead_at"
down_revision: str | None = "011_drop_unused"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "dlq" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("dlq")}
    if "dead_at" not in cols:
        with op.batch_alter_table("dlq") as b:
            b.add_column(sa.Column("dead_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "dlq" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("dlq")}
    if "dead_at" in cols:
        with op.batch_alter_table("dlq") as b:
            b.drop_column("dead_at")
