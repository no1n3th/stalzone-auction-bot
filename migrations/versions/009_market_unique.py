"""Deduplicate market_snapshots and add unique (item_id, quality, upgrade) constraint.

Revision ID: 009_market_unique
Revises: 008_dlq_status
Create Date: 2026-12-03
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

log = logging.getLogger("alembic.runtime.migration")

revision: str = "009_market_unique"
down_revision: str | None = "008_dlq_status"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "market_snapshots" not in insp.get_table_names():
        return
    # Irreversible deduplication: keep only the newest row (MAX(id)) per tier.
    res = bind.execute(sa.text("""
            DELETE FROM market_snapshots
            WHERE id NOT IN (
                SELECT MAX(id)
                FROM market_snapshots
                GROUP BY item_id, quality, upgrade
            )
            """))
    deleted = int(getattr(res, "rowcount", 0) or 0)
    if deleted:
        log.info("009_market_unique deduplicated %d rows from market_snapshots", deleted)

    uqs = {u["name"] for u in insp.get_unique_constraints("market_snapshots")}
    if "uq_market_snapshots_item_q_u" not in uqs:
        with op.batch_alter_table("market_snapshots") as b:
            b.create_unique_constraint(
                "uq_market_snapshots_item_q_u", ["item_id", "quality", "upgrade"]
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "market_snapshots" not in insp.get_table_names():
        return
    uqs = {u["name"] for u in insp.get_unique_constraints("market_snapshots")}
    if "uq_market_snapshots_item_q_u" in uqs:
        with op.batch_alter_table("market_snapshots") as b:
            b.drop_constraint("uq_market_snapshots_item_q_u", type_="unique")
