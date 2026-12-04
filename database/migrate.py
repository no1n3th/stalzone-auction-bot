"""CLI for Alembic migrations and preflight checks: python -m database.migrate <cmd>."""

from __future__ import annotations

import argparse
import asyncio
import sys

from alembic import command
from sqlalchemy.ext.asyncio import create_async_engine

from config.settings import get_settings
from database.engine import Database, normalize_dsn
from migrations.preflight import check_history_constraints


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

    command.upgrade(cfg, args.revision)
    return 0


if __name__ == "__main__":
    sys.exit(main())
