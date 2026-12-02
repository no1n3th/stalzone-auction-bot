"""telegram subscribers + DLQ channel column

Revision ID: 002
Revises: 001
Create Date: 2026-12-02

Adds the ``telegram_subscribers`` table used by the aiogram bot (/subscribe)
and makes the DLQ ``kind`` column a first-class notification ``channel``
("discord" / "telegram").
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "002"
down_revision: str | None = "001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "telegram_subscribers" not in insp.get_table_names():
        op.create_table(
            "telegram_subscribers",
            sa.Column("chat_id", sa.BigInteger(), primary_key=True),
            sa.Column("username", sa.String(length=64), nullable=False, server_default=""),
            sa.Column(
                "subscribed_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )
    # DLQ.kind already stores the channel id; rename for clarity on backends
    # that support it, otherwise keep `kind` (repositories accept both).
    insp = sa.inspect(op.get_bind())
    cols = {c["name"] for c in insp.get_columns("dlq")}
    if "kind" in cols and "channel" not in cols:
        with op.batch_alter_table("dlq") as batch_op:
            batch_op.alter_column("kind", new_column_name="channel")


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    cols = {c["name"] for c in insp.get_columns("dlq")}
    if "channel" in cols and "kind" not in cols:
        with op.batch_alter_table("dlq") as batch_op:
            batch_op.alter_column("channel", new_column_name="kind")
    op.drop_table("telegram_subscribers")
