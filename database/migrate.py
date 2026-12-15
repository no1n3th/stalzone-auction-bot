"""CLI for Alembic migrations, locking, SQLite backup, and preflight checks.

Downgrade policy (BLIND-09) for every migration added in this rollout:
  * a WORKING downgrade that removes exactly what upgrade created (constraint names
    resolved through the naming convention / inspector, not raw names);
  * NO data loss on populated tables, and safe on empty databases;
  * SQLite table rebuilds use ``op.batch_alter_table``;
  * the upgrade -> downgrade -> upgrade round-trip is part of the phase gate
    (see tests/test_migrations_e2e.py and tests/test_migrate.py).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import shutil
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory
from filelock import FileLock
from sqlalchemy import bindparam, create_engine, inspect, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from config.settings import get_settings
from database.engine import (
    _PG_MIGRATION_LOCK_ID,
    Database,
    _sqlite_file_path,
    normalize_dsn,
)
from migrations.preflight import check_history_constraints

log = logging.getLogger("database.migrate")

_BACKUP_KEEP_DEFAULT = 3
_BATCH_TMP_PREFIX = "_alembic_tmp_"
_PG_LOCK_TIMEOUT_DEFAULT_SEC = 60.0
_PG_TRY_LOCK_INTERVAL_SEC = 0.2


def _current_revisions(sync_conn: Connection) -> set[str]:
    """All revisions recorded in alembic_version (empty for a fresh database)."""
    if "alembic_version" not in inspect(sync_conn).get_table_names():
        return set()
    rows = sync_conn.execute(text("SELECT version_num FROM alembic_version")).all()
    return {str(r[0]) for r in rows}


async def _is_at_head(dsn: str) -> bool:
    """True when the database already holds every script head (DB-30 short-circuit).

    Handles an absent version table (fresh database -> proceed) and multiple heads
    explicitly via set comparison rather than a single scalar.
    """
    cfg = Database._alembic_config(dsn)
    heads = set(ScriptDirectory.from_config(cfg).get_heads())
    if not heads:
        return False
    eng = create_async_engine(dsn)
    try:
        async with eng.connect() as conn:
            current = await conn.run_sync(_current_revisions)
    finally:
        await eng.dispose()
    if current and current == heads:
        log.info("migrations_already_at_head revisions=%s", ",".join(sorted(heads)))
        return True
    return False


def _check_violations(violations: dict[str, int]) -> None:
    if violations:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(violations.items()))
        raise RuntimeError(
            f"migration preflight failed; resolve these violations before upgrading: {detail}"
        )


def _backup_keep() -> int:
    raw = os.environ.get("MIGRATION_BACKUP_KEEP", "")
    try:
        n = int(raw)
    except ValueError:
        return _BACKUP_KEEP_DEFAULT
    return n if n >= 1 else _BACKUP_KEEP_DEFAULT


def _required_backup_bytes(sqlite_path: Path) -> int:
    total = sqlite_path.stat().st_size
    wal = sqlite_path.with_name(f"{sqlite_path.name}-wal")
    shm = sqlite_path.with_name(f"{sqlite_path.name}-shm")
    if wal.exists():
        total += wal.stat().st_size
    if shm.exists():
        total += shm.stat().st_size
    return int(total * 1.2)


def _rotate_backups(sqlite_path: Path, newest: Path) -> None:
    """Keep the newest N backups; never delete the one just created."""
    keep = _backup_keep()
    backups = list(sqlite_path.parent.glob(f"{sqlite_path.name}.pre_migrate_*.bak"))
    backups.sort(key=lambda p: p.name, reverse=True)
    survivors = backups[:keep]
    if newest not in survivors:
        survivors.append(newest)
    for p in backups:
        if p not in survivors:
            with contextlib.suppress(OSError):
                p.unlink()


def _backup_sqlite_file(sqlite_path: Path) -> Path | None:
    if not sqlite_path.exists() or sqlite_path.stat().st_size == 0:
        return None
    required = _required_backup_bytes(sqlite_path)
    free = shutil.disk_usage(sqlite_path.parent).free
    if free < required:
        raise RuntimeError(
            f"insufficient disk space for pre-migration backup of {sqlite_path}: "
            f"need ~{required} bytes but only {free} bytes free in {sqlite_path.parent}. "
            "Free disk space (or remove old *.pre_migrate_*.bak copies) and retry."
        )
    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
    dest = sqlite_path.with_name(f"{sqlite_path.name}.pre_migrate_{ts}.bak")
    src_conn = sqlite3.connect(str(sqlite_path))
    try:
        dst_conn = sqlite3.connect(str(dest))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    _rotate_backups(sqlite_path, dest)
    return dest


def _handle_orphan_batch_tables(conn: Connection, backup_path: Path | None) -> None:
    """Resolve orphan Alembic batch-temp tables safely (DB-30, safety-critical).

    base table EXISTS  -> leftover from a failed run: DROP it and warn.
    base table MISSING -> the temp may hold the ONLY copy of the data: never drop or
                          auto-rename; abort with the backup path and recovery instructions.
    """
    tables = set(inspect(conn).get_table_names())
    for tmp in sorted(t for t in tables if t.startswith(_BATCH_TMP_PREFIX)):
        base = tmp[len(_BATCH_TMP_PREFIX) :]
        if base in tables:
            conn.execute(text(f'DROP TABLE "{tmp}"'))
            log.warning("dropped_orphan_batch_temp_table table=%s base=%s", tmp, base)
        else:
            raise RuntimeError(
                f"orphan batch-temp table '{tmp}' has no base table '{base}'; it may hold the "
                f"only copy of that table's data. A pre-migration backup is at: {backup_path}. "
                "Do NOT drop it automatically — inspect the temp table and restore the base "
                "table manually (e.g. rename it back) before retrying the migration."
            )


async def _acquire_pg_lock(lock_conn: AsyncConnection, deadline: float) -> None:
    """Try-lock loop with a deadline comparable to the SQLite file-lock budget (DB-31)."""
    while True:
        got = await lock_conn.scalar(
            text("SELECT pg_try_advisory_lock(:lid)"), {"lid": _PG_MIGRATION_LOCK_ID}
        )
        if got:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"could not acquire PostgreSQL migration advisory lock {_PG_MIGRATION_LOCK_ID} "
                "before the deadline; another migration may be wedged. Inspect pg_locks / "
                "pg_stat_activity for the holder, resolve it, and retry."
            )
        await asyncio.sleep(_PG_TRY_LOCK_INTERVAL_SEC)


async def run_upgrade_locked(async_dsn: str, revision: str = "head") -> None:
    dsn = normalize_dsn(async_dsn)
    # A) At-head short-circuit before any backup, lock, or Alembic invocation (DB-30).
    if revision == "head" and await _is_at_head(dsn):
        return
    url = make_url(dsn)
    sqlite_path = _sqlite_file_path(url)
    if sqlite_path is not None:
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = Path(f"{sqlite_path}.migrate.lock")
        sync_url = f"sqlite:///{sqlite_path}"

        def _locked_sqlite() -> None:
            with FileLock(str(lock_path), timeout=60):
                # B) Preflight before backup and DDL; modifies nothing on failure.
                eng = create_engine(sync_url)
                try:
                    with eng.connect() as conn:
                        _check_violations(check_history_constraints(conn))
                finally:
                    eng.dispose()
                # C) Hardened backup (space check + rotation).
                backup_path = _backup_sqlite_file(sqlite_path)
                # D) Orphan batch-temp tables, under the lock, after backup, before Alembic.
                eng = create_engine(sync_url)
                try:
                    with eng.begin() as conn:
                        _handle_orphan_batch_tables(conn, backup_path)
                finally:
                    eng.dispose()
                Database._run_migrations(dsn, revision=revision)

        await asyncio.to_thread(_locked_sqlite)
        return

    if not dsn.startswith("sqlite"):
        # B) Preflight before lock and DDL.
        pre_eng = create_async_engine(dsn)
        try:
            async with pre_eng.connect() as conn:
                violations = await conn.run_sync(check_history_constraints)
        finally:
            await pre_eng.dispose()
        _check_violations(violations)

        timeout_sec = float(os.environ.get("MIGRATION_PG_LOCK_TIMEOUT_SEC", "60"))
        eng = create_async_engine(dsn)
        try:
            async with eng.connect() as lock_conn:
                # E) statement_timeout set AND restored on the SAME lock-holding connection.
                orig_timeout = await lock_conn.scalar(text("SHOW statement_timeout"))
                await lock_conn.execute(text("SET statement_timeout = 0"))
                await lock_conn.commit()
                deadline = time.monotonic() + timeout_sec
                try:
                    await _acquire_pg_lock(lock_conn, deadline)
                    await asyncio.to_thread(Database._run_migrations, dsn, revision=revision)
                finally:
                    with contextlib.suppress(Exception):
                        await lock_conn.execute(
                            text("SELECT pg_advisory_unlock(:lid)"),
                            {"lid": _PG_MIGRATION_LOCK_ID},
                        )
                    with contextlib.suppress(Exception):
                        await lock_conn.execute(
                            text("SET statement_timeout = :t").bindparams(
                                bindparam("t", literal_execute=True)
                            ),
                            {"t": str(orig_timeout)},
                        )
                    await lock_conn.commit()
        finally:
            await eng.dispose()
        return

    await asyncio.to_thread(Database._run_migrations, dsn, revision=revision)


async def _run_preflight(async_dsn: str) -> dict[str, int]:
    eng = create_async_engine(async_dsn)
    try:
        async with eng.connect() as conn:
            return await conn.run_sync(check_history_constraints)
    finally:
        await eng.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m database.migrate")
    parser.add_argument("action", choices=["upgrade", "check", "preflight"])
    parser.add_argument("--revision", default="head")
    args = parser.parse_args(argv)

    dsn = normalize_dsn(get_settings().database_url)
    cfg = Database._alembic_config(dsn)

    if args.action == "preflight":
        violations = asyncio.run(_run_preflight(dsn))
        return 1 if violations else 0

    if args.action == "check":
        command.check(cfg)
        return 0

    asyncio.run(run_upgrade_locked(dsn, revision=args.revision))
    return 0


if __name__ == "__main__":
    sys.exit(main())
