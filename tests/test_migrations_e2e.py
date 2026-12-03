"""End-to-end Alembic migration verification (upgrade head, check, downgrade/upgrade)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect


async def test_alembic_migrations_upgrade_check_and_downgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_e2e.db"
    async_url = f"sqlite+aiosqlite:///{db_path}"
    sync_url = f"sqlite:///{db_path}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", async_url)

    await asyncio.to_thread(command.upgrade, cfg, "head")
    await asyncio.to_thread(command.check, cfg)

    eng = create_engine(sync_url)
    try:
        insp = inspect(eng)
        tables = set(insp.get_table_names())
        assert {
            "auction_history",
            "notifications",
            "dlq",
            "telegram_subscribers",
            "meta_state",
        } <= tables
    finally:
        eng.dispose()

    await asyncio.to_thread(command.downgrade, cfg, "005_sync_notifications_index")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    await asyncio.to_thread(command.check, cfg)
