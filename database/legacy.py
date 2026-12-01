"""Adoption of pre-v3 databases.

The old project had its own Alembic chain (e.g. revision ``005``) and table
schemas that do not match the v3 ORM. When such a database is detected, all
its tables are renamed to ``legacy_<name>`` (data is preserved, nothing is
dropped) and ``alembic_version`` is reset, so the consolidated ``001_baseline``
migration can start from a clean slate. The ``notes`` table keeps its name so
``001_baseline`` can migrate its rows into ``deals``.
"""

from __future__ import annotations

import logging
from collections.abc import Set as AbstractSet

import sqlalchemy as sa
from sqlalchemy.engine import Connection

logger = logging.getLogger(__name__)

LEGACY_PREFIX = "legacy_"
#: tables that must NOT be renamed during adoption
KEEP_TABLES: AbstractSet[str] = frozenset({"alembic_version", "notes"})
#: candidate column names for the note text in a legacy notes table
NOTE_TEXT_COLUMNS: tuple[str, ...] = ("text", "note", "body", "content")


def unknown_revisions(connection: Connection, known: AbstractSet[str]) -> list[str]:
    """Return revision ids stored in alembic_version that are not in ``known``."""
    inspector = sa.inspect(connection)
    if "alembic_version" not in inspector.get_table_names():
        return []
    rows = connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all()
    return [r for r in rows if r not in known]


def adopt_legacy_schema(connection: Connection, known: AbstractSet[str]) -> bool:
    """Rename pre-v3 tables to legacy_* and reset alembic_version.

    Returns True when a legacy database was detected and adopted.
    Safe to call on fresh or already-migrated databases (no-op then).
    """
    unknown = unknown_revisions(connection, known)
    if not unknown:
        return False
    inspector = sa.inspect(connection)
    tables = set(inspector.get_table_names())
    logger.warning(
        "legacy database detected (alembic revisions %s) — renaming old tables to %s*",
        ",".join(unknown),
        LEGACY_PREFIX,
    )
    for name in sorted(tables - set(KEEP_TABLES)):
        legacy = f"{LEGACY_PREFIX}{name}"
        if legacy in tables:
            connection.execute(sa.text(f'DROP TABLE "{legacy}"'))
        connection.execute(sa.text(f'ALTER TABLE "{name}" RENAME TO "{legacy}"'))
        logger.info("renamed table %s -> %s", name, legacy)
    connection.execute(sa.text("DELETE FROM alembic_version"))
    connection.commit()
    return True


def migrate_legacy_notes(bind: Connection) -> int:
    """Copy rows from a legacy ``notes`` table into ``deals``.

    Column-defensive: the old schema may lack ``migrated`` or name the text
    column differently. After a non-empty migration the notes table is renamed
    to ``legacy_notes`` (an empty notes table is dropped). Returns the number
    of migrated rows.
    """
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "notes" not in tables or "deals" not in tables:
        return 0
    columns = {c["name"] for c in inspector.get_columns("notes")}
    text_col = next((c for c in NOTE_TEXT_COLUMNS if c in columns), None)
    if text_col is None or not {"id", "username"} <= columns:
        logger.warning("legacy notes table has unexpected schema %s — skipping migration", columns)
        return 0
    if "migrated" not in columns:
        bind.execute(
            sa.text("ALTER TABLE notes ADD COLUMN migrated BOOLEAN NOT NULL DEFAULT FALSE")
        )
    rows = bind.execute(
        sa.text(f"SELECT id, username, {text_col} AS txt FROM notes WHERE migrated = 0")
    ).all()
    for row in rows:
        bind.execute(
            sa.text(
                "INSERT INTO deals (username, item_id, rarity, upgrade, amount,"
                " buy_price, status, note, version, created_at, updated_at)"
                " VALUES (:u, :i, 0, 0, 1, 0.0, 'open', :n, 1,"
                " CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"u": row.username, "i": "legacy", "n": f"[note#{row.id}] {row.txt}"},
        )
        bind.execute(sa.text("UPDATE notes SET migrated = 1 WHERE id = :id"), {"id": row.id})
    total = bind.execute(sa.text("SELECT COUNT(*) FROM notes")).scalar_one()
    if total:
        bind.execute(sa.text(f'ALTER TABLE "notes" RENAME TO "{LEGACY_PREFIX}notes"'))
    else:
        bind.execute(sa.text('DROP TABLE "notes"'))
    if rows:
        logger.info("migrated %d legacy notes into deals", len(rows))
    return len(rows)
