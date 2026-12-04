"""Fail-fast guard ensuring unused tables dropped in 011 are not silently left behind.

Revision ID: 013_drop_guard
Revises: 012_dlq_dead_at
Create Date: 2026-12-04
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

log = logging.getLogger("alembic.runtime.migration")

revision: str = "013_drop_guard"
down_revision: str | None = "012_dlq_dead_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UNUSED_TABLES = ("config_kv", "feature_flags", "audit_log", "daily_rollup")


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing = set(insp.get_table_names())
    empty_tables: list[str] = []
    non_empty: list[str] = []
    for tbl in _UNUSED_TABLES:
        if tbl not in existing:
            continue
        cnt = int(bind.execute(sa.text(f"SELECT COUNT(*) FROM {tbl}")).scalar() or 0)
        if cnt == 0:
            empty_tables.append(tbl)
        else:
            non_empty.append(f"{tbl}(rows={cnt})")
    if non_empty:
        raise RuntimeError(
            "013_drop_guard refused to skip non-empty legacy tables: "
            + ", ".join(non_empty)
            + ". Export or truncate them before upgrading to head."
        )
    for tbl in empty_tables:
        op.drop_table(tbl)
        log.info("013_drop_guard dropped empty table %s", tbl)


def downgrade() -> None:
    pass
