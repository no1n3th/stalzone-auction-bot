"""Add subscribe_attempts table for persistent /subscribe rate limiting (F-30).

Revision ID: 015_subscribe_rate_limit
Revises: 014_notifications_created_at
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "015_subscribe_rate_limit"
down_revision: str | None = "014_notifications_created_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BigId = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "subscribe_attempts" not in insp.get_table_names():
        op.create_table(
            "subscribe_attempts",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column(
                "ts",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )
        op.create_index("ix_subscribe_attempts_chat_ts", "subscribe_attempts", ["chat_id", "ts"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "subscribe_attempts" in insp.get_table_names():
        idxs = {i["name"] for i in insp.get_indexes("subscribe_attempts")}
        if "ix_subscribe_attempts_chat_ts" in idxs:
            op.drop_index("ix_subscribe_attempts_chat_ts", table_name="subscribe_attempts")
        op.drop_table("subscribe_attempts")
