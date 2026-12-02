"""baseline: create all tables (scanner/analytics/notify schema)

Revision ID: 001
Revises:
Create Date: 2026-11-20

Web/deals/users legacy tables and the notes -> deals migration were removed
(see CHANGELOG.md); this baseline creates only the auction monitor schema.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from database.orm import Base

revision: str = "001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Idempotent + partial-safe: create_all(checkfirst=True) skips tables that
    # already exist (e.g. a previous interrupted run or a pre-existing DB).
    bind = op.get_bind()
    Base.metadata.create_all(bind, checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    for table in reversed(Base.metadata.sorted_tables):
        table.drop(bind, checkfirst=True)
