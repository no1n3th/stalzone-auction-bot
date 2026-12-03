"""Deduplicate auction_history and add unique sale constraint.

Revision ID: 003_history_dedup
Revises: 002
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "003_history_dedup"
down_revision: str | None = "002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        DELETE FROM auction_history
        WHERE id NOT IN (
            SELECT MIN(id) FROM auction_history
            GROUP BY item_id, quality, upgrade, created_at, price
        )
    """)
    insp = sa.inspect(op.get_bind())
    cols = {c["name"] for c in insp.get_columns("auction_history")}
    idxs = {i["name"] for i in insp.get_indexes("auction_history")}
    uqs = {u["name"] for u in insp.get_unique_constraints("auction_history")}
    with op.batch_alter_table("auction_history") as b:
        if "seq" not in cols:
            b.add_column(sa.Column("seq", sa.Integer(), nullable=False, server_default="0"))
        if "ix_auction_history_item_id" in idxs:
            b.drop_index("ix_auction_history_item_id")
        if "uq_history_sale" not in uqs:
            b.create_unique_constraint(
                "uq_history_sale", ["item_id", "quality", "upgrade", "created_at", "price", "seq"]
            )
        if "ix_history_created_at" not in idxs:
            b.create_index("ix_history_created_at", ["created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "auction_history" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("auction_history")}
    idxs = {i["name"] for i in insp.get_indexes("auction_history")}
    uqs = {u["name"] for u in insp.get_unique_constraints("auction_history")}
    with op.batch_alter_table("auction_history") as b:
        if "ix_history_created_at" in idxs:
            b.drop_index("ix_history_created_at")
        if "uq_history_sale" in uqs:
            b.drop_constraint("uq_history_sale", type_="unique")
        if "seq" in cols:
            b.drop_column("seq")
