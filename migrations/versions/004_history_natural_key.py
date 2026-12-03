"""Use natural unique key on auction_history without seq and add due DLQ index."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "004_history_natural_key"
down_revision = "003_history_dedup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "auction_history" in tables:
        op.execute(
            """
            DELETE FROM auction_history
            WHERE id NOT IN (
                SELECT MIN(id)
                FROM auction_history
                GROUP BY item_id, quality, upgrade, created_at, price
            )
            """
        )
        cols = {c["name"] for c in insp.get_columns("auction_history")}
        uqs = {u["name"] for u in insp.get_unique_constraints("auction_history")}
        idxs = {i["name"] for i in insp.get_indexes("auction_history")}

        with op.batch_alter_table("auction_history") as batch:
            if "uq_history_sale" in uqs:
                batch.drop_constraint("uq_history_sale", type_="unique")
            if "seq" in cols:
                batch.drop_column("seq")
            if "ix_auction_history_item_id" in idxs:
                batch.drop_index("ix_auction_history_item_id")
            batch.create_unique_constraint(
                "uq_history_sale",
                ["item_id", "quality", "upgrade", "created_at", "price"],
            )
            if "ix_history_created_at" not in idxs:
                batch.create_index("ix_history_created_at", ["created_at"])

    if "market_snapshots" in tables:
        m_idxs = {i["name"] for i in insp.get_indexes("market_snapshots")}
        if "ix_market_snapshots_item_id" in m_idxs:
            op.drop_index("ix_market_snapshots_item_id", table_name="market_snapshots")

    if "notifications" in tables:
        n_idxs = {i["name"] for i in insp.get_indexes("notifications")}
        if "ix_notifications_item_id" in n_idxs:
            op.drop_index("ix_notifications_item_id", table_name="notifications")

    if "dlq" in tables:
        d_idxs = {i["name"] for i in insp.get_indexes("dlq")}
        if "ix_dlq_due" not in d_idxs:
            op.create_index(
                "ix_dlq_due",
                "dlq",
                ["next_retry_at"],
                sqlite_where=sa.text("done = 0"),
                postgresql_where=sa.text("done = false"),
            )


def downgrade() -> None:
    # Irreversible data deduplication; only revert auxiliary index.
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "dlq" in insp.get_table_names():
        d_idxs = {i["name"] for i in insp.get_indexes("dlq")}
        if "ix_dlq_due" in d_idxs:
            op.drop_index("ix_dlq_due", table_name="dlq")
