"""End-to-end Alembic migration verification (upgrade head, check, downgrade/upgrade)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect


def test_alembic_migrations_upgrade_check_and_downgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_e2e.db"
    sync_url = f"sqlite:///{db_path}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", sync_url)

    command.upgrade(cfg, "head")
    command.check(cfg)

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

    command.downgrade(cfg, "005_sync_notifications_index")
    command.upgrade(cfg, "head")
    command.check(cfg)
