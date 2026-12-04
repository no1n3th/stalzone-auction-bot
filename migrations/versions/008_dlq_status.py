"""Add status, locked_until, last_error to dlq.

Revision ID: 008_dlq_status
Revises: 007_schema_conventions
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "008_dlq_status"
down_revision: str | None = "007_schema_conventions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "dlq" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("dlq")}
    with op.batch_alter_table("dlq") as b:
        if "status" not in cols:
            b.add_column(
                sa.Column(
                    "status",
                    sa.String(length=16),
                    nullable=False,
                    server_default=sa.text("'pending'"),
                )
            )
        if "locked_until" not in cols:
            b.add_column(sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))
        if "last_error" not in cols:
            b.add_column(
                sa.Column(
                    "last_error",
                    sa.String(length=500),
                    nullable=False,
                    server_default=sa.text("''"),
                )
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "dlq" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("dlq")}
    with op.batch_alter_table("dlq") as b:
        for col in ("last_error", "locked_until", "status"):
            if col in cols:
                b.drop_column(col)
