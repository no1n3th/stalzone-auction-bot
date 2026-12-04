"""Align server_defaults and partial DLQ index with ORM conventions.

Revision ID: 007_schema_conventions
Revises: 006_history_check_constraints
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "007_schema_conventions"
down_revision: str | None = "006_history_check_constraints"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    is_sqlite = bind.dialect.name == "sqlite"

    if "auction_history" in tables:
        with op.batch_alter_table(
            "auction_history", recreate="always" if is_sqlite else "auto"
        ) as b:
            b.alter_column(
                "quality", existing_type=sa.Integer(), nullable=False, server_default=sa.text("0")
            )
            b.alter_column(
                "upgrade", existing_type=sa.Integer(), nullable=False, server_default=sa.text("0")
            )
            b.alter_column(
                "amount", existing_type=sa.Integer(), nullable=False, server_default=sa.text("1")
            )
            b.alter_column(
                "source",
                existing_type=sa.String(length=16),
                nullable=False,
                server_default=sa.text("'history'"),
            )
            b.alter_column(
                "created_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            )

    if "sent_lots" in tables:
        with op.batch_alter_table("sent_lots", recreate="always" if is_sqlite else "auto") as b:
            b.alter_column(
                "created_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            )

    if "dlq" in tables:
        d_idxs = {i["name"] for i in insp.get_indexes("dlq")}
        if "ix_dlq_due" in d_idxs:
            op.drop_index("ix_dlq_due", table_name="dlq")
        with op.batch_alter_table("dlq", recreate="always" if is_sqlite else "auto") as b:
            b.alter_column(
                "channel",
                existing_type=sa.String(length=32),
                nullable=False,
                server_default=sa.text("'discord'"),
            )
            b.alter_column(
                "attempts", existing_type=sa.Integer(), nullable=False, server_default=sa.text("0")
            )
            b.alter_column(
                "next_retry_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            )
            b.alter_column(
                "done", existing_type=sa.Boolean(), nullable=False, server_default=sa.false()
            )
            b.alter_column(
                "created_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            )
        op.create_index(
            "ix_dlq_due",
            "dlq",
            ["next_retry_at"],
            sqlite_where=sa.text("done = 0"),
            postgresql_where=sa.text("done = false"),
        )

    if "market_snapshots" in tables:
        with op.batch_alter_table(
            "market_snapshots", recreate="always" if is_sqlite else "auto"
        ) as b:
            b.alter_column(
                "quality", existing_type=sa.Integer(), nullable=False, server_default=sa.text("0")
            )
            b.alter_column(
                "upgrade", existing_type=sa.Integer(), nullable=False, server_default=sa.text("0")
            )
            b.alter_column(
                "lots_count",
                existing_type=sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            )
            b.alter_column(
                "created_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            )

    if "notifications" in tables:
        with op.batch_alter_table("notifications", recreate="always" if is_sqlite else "auto") as b:
            b.alter_column(
                "item_id",
                existing_type=sa.String(length=32),
                nullable=False,
                server_default=sa.text("''"),
            )
            b.alter_column(
                "payload",
                existing_type=sa.Text(),
                nullable=False,
                server_default=sa.text("'{}'"),
            )
            b.alter_column(
                "created_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            )

    if "meta_state" in tables:
        with op.batch_alter_table("meta_state", recreate="always" if is_sqlite else "auto") as b:
            b.alter_column(
                "value", existing_type=sa.Text(), nullable=False, server_default=sa.text("''")
            )
            b.alter_column(
                "updated_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            )


def downgrade() -> None:
    pass
