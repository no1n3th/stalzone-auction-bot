"""End-to-end Alembic migration verification (SQLite + PostgreSQL 16, strict compare)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from database.orm import Base


def _compare_sync(conn) -> list:
    mc = MigrationContext.configure(
        conn,
        opts={
            "target_metadata": Base.metadata,
            "compare_type": True,
            "compare_server_default": True,
        },
    )
    return compare_metadata(mc, Base.metadata)


async def _strict_schema_diffs_async(async_url: str) -> list:
    eng = create_async_engine(async_url)
    try:
        async with eng.connect() as conn:
            return await conn.run_sync(_compare_sync)
    finally:
        await eng.dispose()


def _strict_schema_diffs(sync_url: str) -> list:
    eng = create_engine(sync_url)
    try:
        with eng.connect() as conn:
            return _compare_sync(conn)
    finally:
        eng.dispose()


def test_migrations_do_not_import_database_orm() -> None:
    versions_dir = Path("migrations/versions")
    for py_file in versions_dir.glob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "database.orm" not in content, f"{py_file} must not import database.orm"


async def test_alembic_migrations_fresh_and_from_004_sqlite(tmp_path: Path) -> None:
    # (a) Fresh DB -> head == ORM
    db_path = tmp_path / "mig_e2e.db"
    async_url = f"sqlite+aiosqlite:///{db_path}"
    sync_url = f"sqlite:///{db_path}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", async_url)

    await asyncio.to_thread(command.upgrade, cfg, "head")
    await asyncio.to_thread(command.check, cfg)
    assert _strict_schema_diffs(sync_url) == []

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
            "sent_lots",
            "market_snapshots",
        } <= tables
        # Unused empty tables dropped by 011_drop_unused
        assert {"config_kv", "feature_flags", "audit_log", "daily_rollup"}.isdisjoint(tables)

        # Partial index predicate on dlq
        dlq_idxs = {i["name"]: i for i in insp.get_indexes("dlq")}
        assert "ix_dlq_due" in dlq_idxs
        where_sql = str(dlq_idxs["ix_dlq_due"].get("dialect_options", {}).get("sqlite_where", ""))
        assert "done = 0" in where_sql

        # Unique constraint on market_snapshots
        ms_uqs = {u["name"] for u in insp.get_unique_constraints("market_snapshots")}
        assert "uq_market_snapshots_item_q_u" in ms_uqs
    finally:
        eng.dispose()

    # (d) Downgrade one step and upgrade back
    await asyncio.to_thread(command.downgrade, cfg, "010_sent_lots_queued")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert _strict_schema_diffs(sync_url) == []

    # (b) Upgrade from revision 004 with existing data preserves rows
    db_004 = tmp_path / "from_004.db"
    cfg_004 = Config("alembic.ini")
    cfg_004.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_004}")
    await asyncio.to_thread(command.upgrade, cfg_004, "004_history_natural_key")

    eng4 = create_engine(f"sqlite:///{db_004}")
    try:
        with eng4.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO auction_history (item_id, quality, upgrade, price, amount, source, created_at) "
                    "VALUES ('y5vw', 4, 0, 100000.0, 1, 'history', '2026-12-01 10:00:00')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO market_snapshots (item_id, quality, upgrade, min_price, lots_count, created_at) "
                    "VALUES ('y5vw', 4, 0, 95000.0, 2, '2026-12-01 10:00:00')"
                )
            )
    finally:
        eng4.dispose()

    await asyncio.to_thread(command.upgrade, cfg_004, "head")
    assert _strict_schema_diffs(f"sqlite:///{db_004}") == []

    eng4_after = create_engine(f"sqlite:///{db_004}")
    try:
        with eng4_after.connect() as conn:
            hist_cnt = conn.execute(text("SELECT COUNT(*) FROM auction_history")).scalar()
            snap_cnt = conn.execute(text("SELECT COUNT(*) FROM market_snapshots")).scalar()
            assert hist_cnt == 1
            assert snap_cnt == 1
    finally:
        eng4_after.dispose()


@pytest.mark.slow
async def test_alembic_migrations_postgresql16() -> None:
    pg_url = os.environ.get("TEST_POSTGRES_URL", "")
    if not pg_url:
        pytest.skip("PostgreSQL 16 unavailable (set TEST_POSTGRES_URL to run PG16 migration E2E)")
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", pg_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert await _strict_schema_diffs_async(pg_url) == []


@pytest.mark.slow
async def test_pg16_concurrent_replace_and_dlq_skip_locked() -> None:
    pg_url = os.environ.get("TEST_POSTGRES_URL", "")
    if not pg_url:
        pytest.skip("PostgreSQL 16 unavailable (set TEST_POSTGRES_URL to run PG16 concurrency E2E)")
    from database.engine import Database
    from database.repositories.misc import DLQRepository, MarketRepository

    db = Database(pg_url, run_migrations=True)
    await db.connect()
    try:

        async def _snap(price: float) -> None:
            async with db.session(write=True) as ses:
                await MarketRepository(ses).replace_for_item(
                    "pg_item", [{"quality": 4, "upgrade": 0, "min_price": price, "lots_count": 1}]
                )

        await asyncio.gather(_snap(1000.0), _snap(950.0))
        async with db.session_ro() as ses:
            assert len(await MarketRepository(ses).all_for_item("pg_item")) == 1

        async with db.session(write=True) as ses:
            r = await DLQRepository(ses).add("discord", {"pg": 1})
        async with db.session(write=True) as s1, db.session(write=True) as s2:
            d1 = await DLQRepository(s1).due(limit=10, channels=["discord"])
            d2 = await DLQRepository(s2).due(limit=10, channels=["discord"])
            assert len(d1) + len(d2) == 1
            await DLQRepository(s1).mark_done(r.id)
    finally:
        await db.close()


async def test_connect_without_migrations_fails_on_stale_revision_and_sqlite_backup(
    tmp_path: Path,
) -> None:
    from database.engine import Database
    from database.migrate import run_upgrade_locked

    db_path = tmp_path / "stale_rev.db"
    dsn = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    await run_upgrade_locked(dsn, revision="014_notifications_created_at")

    # run_migrations=False must fail fast when DB revision lags behind head
    db_stale = Database(dsn, run_migrations=False)
    with pytest.raises(RuntimeError, match="does not match head"):
        await db_stale.connect()

    # Upgrading creates a .pre_migrate_*.bak SQLite backup before running DDL
    await run_upgrade_locked(dsn, revision="head")
    backups = list(tmp_path.glob("stale_rev.db.pre_migrate_*.bak"))
    assert len(backups) == 1

    db_ok = Database(dsn, run_migrations=False)
    await db_ok.connect()
    await db_ok.close()


async def test_006_check_constraints_roundtrip_empty_and_populated(tmp_path: Path) -> None:
    """BLIND-09/DB-34: upgrade->downgrade->upgrade on empty and populated SQLite DBs,
    with a working 006 downgrade and no duplicated CHECK constraints."""
    for populated in (False, True):
        db_path = tmp_path / f"ck_{int(populated)}.db"
        sync_url = f"sqlite:///{db_path}"
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path}")
        await asyncio.to_thread(command.upgrade, cfg, "head")
        if populated:
            eng = create_engine(sync_url)
            with eng.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO auction_history (item_id, quality, upgrade, price, amount, source, created_at) "
                        "VALUES ('y5vw', 4, 0, 100000.0, 1, 'history', '2026-12-01 10:00:00')"
                    )
                )
            eng.dispose()

        # General one-step round-trip.
        await asyncio.to_thread(command.downgrade, cfg, "-1")
        await asyncio.to_thread(command.upgrade, cfg, "head")
        assert _strict_schema_diffs(sync_url) == []

        # Exercise 006 specifically: downgrade below it, upgrade back twice (idempotent).
        await asyncio.to_thread(command.downgrade, cfg, "005_sync_notifications_index")
        await asyncio.to_thread(command.upgrade, cfg, "head")
        await asyncio.to_thread(command.upgrade, cfg, "head")
        eng = create_engine(sync_url)
        try:
            with eng.connect() as conn:
                checks = [c["name"] for c in inspect(conn).get_check_constraints("auction_history")]
                cnt = conn.execute(text("SELECT COUNT(*) FROM auction_history")).scalar()
        finally:
            eng.dispose()
        assert len(checks) == 4 and len(set(checks)) == 4  # no duplicated CHECKs
        assert cnt == (1 if populated else 0)  # no data loss
        assert _strict_schema_diffs(sync_url) == []


@pytest.mark.slow
async def test_006_check_constraints_roundtrip_postgresql16() -> None:
    pg_url = os.environ.get("TEST_POSTGRES_URL", "")
    if not pg_url:
        pytest.skip("PostgreSQL 16 unavailable (set TEST_POSTGRES_URL to run PG16 round-trip E2E)")
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", pg_url)
    await asyncio.to_thread(command.upgrade, cfg, "head")
    await asyncio.to_thread(command.downgrade, cfg, "-1")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    assert await _strict_schema_diffs_async(pg_url) == []
    await asyncio.to_thread(command.downgrade, cfg, "005_sync_notifications_index")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    eng = create_async_engine(pg_url)
    try:
        async with eng.connect() as conn:
            checks = await conn.run_sync(
                lambda c: [x["name"] for x in inspect(c).get_check_constraints("auction_history")]
            )
    finally:
        await eng.dispose()
    assert len(checks) == 4 and len(set(checks)) == 4
    assert await _strict_schema_diffs_async(pg_url) == []
