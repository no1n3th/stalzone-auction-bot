"""CLI for Alembic migrations and preflight checks: python -m database.migrate <cmd>."""

from __future__ import annotations

import argparse
import sys

from alembic import command
from sqlalchemy import create_engine

from config.settings import get_settings
from database.engine import Database, normalize_dsn
from migrations.preflight import check_history_constraints


def _sync_dsn(async_dsn: str) -> str:
    return async_dsn.replace("sqlite+aiosqlite://", "sqlite://").replace(
        "postgresql+asyncpg://", "postgresql://"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m database.migrate")
    parser.add_argument("action", choices=["upgrade", "check", "preflight"])
    parser.add_argument("--revision", default="head")
    args = parser.parse_args(argv)

    dsn = normalize_dsn(get_settings().database_url)
    cfg = Database._alembic_config(dsn)

    if args.action == "preflight":
        eng = create_engine(_sync_dsn(dsn))
        try:
            with eng.connect() as conn:
                violations = check_history_constraints(conn)
        finally:
            eng.dispose()
        return 1 if violations else 0

    if args.action == "check":
        command.check(cfg)
        return 0

    command.upgrade(cfg, args.revision)
    return 0


if __name__ == "__main__":
    sys.exit(main())
