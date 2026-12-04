"""baseline: create initial tables (scanner/analytics/notify schema)

Revision ID: 001
Revises:
Create Date: 2026-11-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BigId = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "auction_history" not in tables:
        op.create_table(
            "auction_history",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("item_id", sa.String(length=32), nullable=False),
            sa.Column("quality", sa.Integer(), nullable=False),
            sa.Column("upgrade", sa.Integer(), nullable=False),
            sa.Column("price", sa.Float(), nullable=False),
            sa.Column("amount", sa.Integer(), nullable=False),
            sa.Column("source", sa.String(length=16), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_auction_history_item_id", "auction_history", ["item_id"])
        op.create_index(
            "ix_history_item_q_u",
            "auction_history",
            ["item_id", "quality", "upgrade", "created_at"],
        )

    if "daily_rollup" not in tables:
        op.create_table(
            "daily_rollup",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("day", sa.String(length=10), nullable=False),
            sa.Column("item_id", sa.String(length=32), nullable=False),
            sa.Column("quality", sa.Integer(), nullable=False),
            sa.Column("upgrade", sa.Integer(), nullable=False),
            sa.Column("avg_price", sa.Float(), nullable=False),
            sa.Column("min_price", sa.Float(), nullable=False),
            sa.Column("max_price", sa.Float(), nullable=False),
            sa.Column("volume", sa.Integer(), nullable=False),
            sa.UniqueConstraint("day", "item_id", "quality", "upgrade"),
        )
        op.create_index("ix_daily_rollup_item_id", "daily_rollup", ["item_id"])

    if "sent_lots" not in tables:
        op.create_table(
            "sent_lots",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("signature", sa.String(length=128), nullable=False),
            sa.Column("item_id", sa.String(length=32), nullable=False),
            sa.Column("price", sa.Float(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_sent_lots_signature", "sent_lots", ["signature"], unique=True)
        op.create_index("ix_sent_lots_item_id", "sent_lots", ["item_id"])

    if "dlq" not in tables:
        op.create_table(
            "dlq",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("kind", sa.String(length=32), nullable=False),
            sa.Column("payload", sa.Text(), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("done", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )

    if "config_kv" not in tables:
        op.create_table(
            "config_kv",
            sa.Column("key", sa.String(length=128), primary_key=True),
            sa.Column("value", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    if "audit_log" not in tables:
        op.create_table(
            "audit_log",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("username", sa.String(length=64), nullable=False),
            sa.Column("action", sa.String(length=64), nullable=False),
            sa.Column("details", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_audit_log_username", "audit_log", ["username"])

    if "feature_flags" not in tables:
        op.create_table(
            "feature_flags",
            sa.Column("name", sa.String(length=64), primary_key=True),
            sa.Column("enabled", sa.Boolean(), nullable=False),
        )

    if "market_snapshots" not in tables:
        op.create_table(
            "market_snapshots",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("item_id", sa.String(length=32), nullable=False),
            sa.Column("quality", sa.Integer(), nullable=False),
            sa.Column("upgrade", sa.Integer(), nullable=False),
            sa.Column("min_price", sa.Float(), nullable=False),
            sa.Column("lots_count", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_market_snapshots_item_id", "market_snapshots", ["item_id"])
        op.create_index("ix_market_item_q_u", "market_snapshots", ["item_id", "quality", "upgrade"])

    if "notifications" not in tables:
        op.create_table(
            "notifications",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("event_type", sa.String(length=32), nullable=False),
            sa.Column("item_id", sa.String(length=32), nullable=False),
            sa.Column("payload", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_notifications_item_id", "notifications", ["item_id"])
        op.create_index("ix_notifications_type", "notifications", ["event_type", "created_at"])

    if "meta_state" not in tables:
        op.create_table(
            "meta_state",
            sa.Column("key", sa.String(length=192), primary_key=True),
            sa.Column("value", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for name in (
        "meta_state",
        "notifications",
        "market_snapshots",
        "feature_flags",
        "audit_log",
        "config_kv",
        "dlq",
        "sent_lots",
        "daily_rollup",
        "auction_history",
    ):
        if name in existing:
            op.drop_table(name)
