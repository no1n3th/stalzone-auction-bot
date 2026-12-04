"""Drop unused tables (config_kv, feature_flags, audit_log, daily_rollup) when empty.

Revision ID: 011_drop_unused
Revises: 010_sent_lots_queued
Create Date: 2026-12-03
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

log = logging.getLogger("alembic.runtime.migration")

revision: str = "011_drop_unused"
down_revision: str | None = "010_sent_lots_queued"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BigId = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_TABLES = ("config_kv", "feature_flags", "audit_log", "daily_rollup")


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing = set(insp.get_table_names())
    empty_tables: list[str] = []
    non_empty: list[str] = []
    for tbl in _TABLES:
        if tbl not in existing:
            continue
        cnt = int(bind.execute(sa.text(f"SELECT COUNT(*) FROM {tbl}")).scalar() or 0)
        if cnt == 0:
            empty_tables.append(tbl)
        else:
            non_empty.append(f"{tbl}(rows={cnt})")
    if non_empty:
        raise RuntimeError(
            "011_drop_unused refused to drop legacy tables when non-empty tables exist: "
            + ", ".join(non_empty)
        )
    for tbl in empty_tables:
        op.drop_table(tbl)
        log.info("011_drop_unused dropped empty table %s", tbl)


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing = set(insp.get_table_names())

    if "config_kv" not in existing:
        op.create_table(
            "config_kv",
            sa.Column("key", sa.String(length=128), primary_key=True),
            sa.Column("value", sa.Text(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    if "feature_flags" not in existing:
        op.create_table(
            "feature_flags",
            sa.Column("name", sa.String(length=64), primary_key=True),
            sa.Column("enabled", sa.Boolean(), nullable=False),
        )
    if "audit_log" not in existing:
        op.create_table(
            "audit_log",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("username", sa.String(length=64), nullable=False),
            sa.Column("action", sa.String(length=64), nullable=False),
            sa.Column("details", sa.Text(), nullable=False, server_default=sa.text("''")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_audit_log_username", "audit_log", ["username"])
    if "daily_rollup" not in existing:
        op.create_table(
            "daily_rollup",
            sa.Column("id", _BigId, primary_key=True, autoincrement=True),
            sa.Column("day", sa.String(length=10), nullable=False),
            sa.Column("item_id", sa.String(length=32), nullable=False),
            sa.Column("quality", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("upgrade", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("avg_price", sa.Float(), nullable=False),
            sa.Column("min_price", sa.Float(), nullable=False),
            sa.Column("max_price", sa.Float(), nullable=False),
            sa.Column("volume", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.UniqueConstraint("day", "item_id", "quality", "upgrade", name="uq_daily_rollup_key"),
        )
