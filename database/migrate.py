"""CLI for Alembic migrations, locking, SQLite backup, and preflight checks."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from alembic import command
from filelock import FileLock
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from config.settings import get_settings
from database.engine import Database, _sqlite_file_path, normalize_dsn
from migrations.preflight import check_history_constraints

_PG_MIGRATION_LOCK_ID = 742819401


def _backup_sqlite_file(sqlite_path: Path) -> Path | None:
    if not sqlite_path.exists() or sqlite_path.stat().st_size == 0:
        return None
    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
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
    return dest


async def run_upgrade_locked(async_dsn: str, revision: str = "head") -> None:
    dsn = normalize_dsn(async_dsn)
    url = make_url(dsn)
    sqlite_path = _sqlite_file_path(url)
    if sqlite_path is not None:
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = Path(f"{sqlite_path}.migrate.lock")

        def _locked_sqlite() -> None:
            with FileLock(str(lock_path), timeout=60):
                _backup_sqlite_file(sqlite_path)
                Database._run_migrations(dsn, revision=revision)

        await asyncio.to_thread(_locked_sqlite)
        return

    if not dsn.startswith("sqlite"):
        eng = create_async_engine(dsn)
        try:
            async with eng.connect() as lock_conn:
                await lock_conn.execute(
                    text("SELECT pg_advisory_lock(:lid)"), {"lid": _PG_MIGRATION_LOCK_ID}
                )
                try:
                    await lock_conn.execute(text("SET statement_timeout = 0"))
                    await lock_conn.commit()
                    await asyncio.to_thread(Database._run_migrations, dsn, revision=revision)
                finally:
                    with contextlib.suppress(Exception):
                        await lock_conn.execute(
                            text("SELECT pg_advisory_unlock(:lid)"),
                            {"lid": _PG_MIGRATION_LOCK_ID},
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
