"""DB-30/DB-31 migration-runner hardening: at-head short-circuit, preflight-before-backup,
backup space/rotation, orphan batch-temp safety, advisory-lock deadline, single lock id."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from database import migrate


def _dsn(db_path: Path) -> str:
    return f"sqlite+aiosqlite:///{db_path.as_posix()}"


def _sync(db_path: Path) -> str:
    return f"sqlite:///{db_path}"


def _tables(db_path: Path) -> list[str]:
    eng = create_engine(_sync(db_path))
    try:
        with eng.connect() as conn:
            return inspect(conn).get_table_names()
    finally:
        eng.dispose()


async def _to_revision(db_path: Path, revision: str) -> None:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", _dsn(db_path))
    await asyncio.to_thread(command.upgrade, cfg, revision)


async def test_at_head_short_circuit_no_backup_no_alembic(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "head.db"
    await migrate.run_upgrade_locked(_dsn(db_path), revision="head")

    calls: list[str] = []
    monkeypatch.setattr(
        migrate.Database,
        "_run_migrations",
        staticmethod(lambda *a, **k: calls.append("alembic")),
    )
    monkeypatch.setattr(migrate, "_backup_sqlite_file", lambda p: calls.append("backup"))

    await migrate.run_upgrade_locked(_dsn(db_path), revision="head")
    assert calls == []  # neither Alembic nor backup invoked while already at head
    assert list(tmp_path.glob("head.db.pre_migrate_*.bak")) == []


async def test_fresh_db_without_version_table_proceeds(tmp_path) -> None:
    db_path = tmp_path / "fresh.db"
    assert not db_path.exists()
    await migrate.run_upgrade_locked(_dsn(db_path), revision="head")
    assert "alembic_version" in _tables(db_path)
    eng = create_engine(_sync(db_path))
    try:
        with eng.connect() as conn:
            rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    finally:
        eng.dispose()
    assert rev  # migrated to a real revision


async def test_preflight_violation_aborts_before_backup_byte_unchanged(tmp_path) -> None:
    db_path = tmp_path / "dirty.db"
    await _to_revision(db_path, "005_sync_notifications_index")
    eng = create_engine(_sync(db_path))
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO auction_history (item_id, quality, upgrade, price, amount, source, created_at) "
                "VALUES ('x', 4, 0, -5.0, 1, 'history', '2026-12-01 10:00:00')"
            )
        )
    eng.dispose()
    before = db_path.read_bytes()

    with pytest.raises(RuntimeError) as ei:
        await migrate.run_upgrade_locked(_dsn(db_path), revision="head")
    assert "preflight failed" in str(ei.value)
    assert "price_out_of_range" in str(ei.value)
    assert db_path.read_bytes() == before
    assert list(tmp_path.glob("dirty.db.pre_migrate_*.bak")) == []


async def test_insufficient_space_aborts_before_copy(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "space.db"
    await _to_revision(db_path, "005_sync_notifications_index")
    monkeypatch.setattr(
        migrate.shutil, "disk_usage", lambda p: SimpleNamespace(free=1, used=0, total=1)
    )
    with pytest.raises(RuntimeError, match="insufficient disk space"):
        await migrate.run_upgrade_locked(_dsn(db_path), revision="head")
    assert list(tmp_path.glob("space.db.pre_migrate_*.bak")) == []


def test_backup_rotation_keeps_newest_n(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MIGRATION_BACKUP_KEEP", "3")
    db_path = tmp_path / "rot.db"
    eng = create_engine(_sync(db_path))
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER)"))
        conn.execute(text("INSERT INTO t VALUES (1)"))
    eng.dispose()

    created: list[Path] = []
    for _ in range(5):
        dest = migrate._backup_sqlite_file(db_path)
        assert dest is not None
        created.append(dest)
        time.sleep(0.01)

    backups = set(tmp_path.glob("rot.db.pre_migrate_*.bak"))
    assert len(backups) == 3
    assert created[-1] in backups  # never deletes the one just created
    assert backups == set(created[-3:])  # exactly the newest N


async def test_orphan_batch_temp_with_base_dropped_then_upgrade(tmp_path) -> None:
    db_path = tmp_path / "orph.db"
    await _to_revision(db_path, "005_sync_notifications_index")
    eng = create_engine(_sync(db_path))
    with eng.begin() as conn:
        conn.execute(text('CREATE TABLE "_alembic_tmp_auction_history" (id INTEGER)'))
    eng.dispose()

    # Attach directly to the migrate logger: Alembic's fileConfig reconfigures the
    # root logger during upgrade, which would detach a root-level caplog handler.
    messages: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    handler = _Capture()
    lg = logging.getLogger("database.migrate")
    lg.addHandler(handler)
    lg.setLevel(logging.WARNING)
    try:
        await migrate.run_upgrade_locked(_dsn(db_path), revision="head")
    finally:
        lg.removeHandler(handler)
    assert any("dropped_orphan_batch_temp_table" in m for m in messages)
    tables = _tables(db_path)
    assert "_alembic_tmp_auction_history" not in tables
    assert "auction_history" in tables


async def test_orphan_batch_temp_without_base_aborts_rows_intact(tmp_path) -> None:
    db_path = tmp_path / "orph2.db"
    await _to_revision(db_path, "005_sync_notifications_index")
    eng = create_engine(_sync(db_path))
    with eng.begin() as conn:
        conn.execute(text('CREATE TABLE "_alembic_tmp_ghost" (id INTEGER, data TEXT)'))
        conn.execute(text("INSERT INTO _alembic_tmp_ghost VALUES (1, 'precious')"))
    eng.dispose()

    with pytest.raises(RuntimeError) as ei:
        await migrate.run_upgrade_locked(_dsn(db_path), revision="head")
    msg = str(ei.value)
    assert "_alembic_tmp_ghost" in msg
    assert ".pre_migrate_" in msg  # backup path included for manual recovery

    eng = create_engine(_sync(db_path))
    try:
        with eng.connect() as conn:
            assert "_alembic_tmp_ghost" in inspect(conn).get_table_names()
            rows = conn.execute(text("SELECT data FROM _alembic_tmp_ghost")).all()
    finally:
        eng.dispose()
    assert rows == [("precious",)]  # only copy of the data preserved


def test_lock_id_defined_in_exactly_one_module() -> None:
    import database.engine as eng_mod

    eng_src = Path(eng_mod.__file__).read_text(encoding="utf-8")
    mig_src = Path(migrate.__file__).read_text(encoding="utf-8")
    assert eng_src.count("_PG_MIGRATION_LOCK_ID =") == 1
    assert "_PG_MIGRATION_LOCK_ID =" not in mig_src  # imported, not redefined
    assert migrate._PG_MIGRATION_LOCK_ID == eng_mod._PG_MIGRATION_LOCK_ID


@pytest.mark.slow
async def test_pg_advisory_lock_deadline_and_statement_timeout_spy() -> None:
    pg_url = os.environ.get("TEST_POSTGRES_URL", "")
    if not pg_url:
        pytest.skip("PostgreSQL 16 unavailable (set TEST_POSTGRES_URL to run PG16 lock E2E)")
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import create_async_engine

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", pg_url)
    # Ensure the DB is below head so the upgrade actually takes the lock.
    await asyncio.to_thread(command.downgrade, cfg, "015_subscribe_rate_limit")

    captured: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        if "statement_timeout" in statement:
            captured.append(statement)

    event.listen(Engine, "before_cursor_execute", before)
    try:
        await migrate.run_upgrade_locked(pg_url, revision="head")
    finally:
        event.remove(Engine, "before_cursor_execute", before)
    assert any("SET statement_timeout = 0" in s for s in captured)
    assert any(s.startswith("SET statement_timeout =") and "= 0" not in s for s in captured)

    # Held lock -> bounded failure with a clear message.
    holder = create_async_engine(pg_url)
    hconn = await holder.connect()
    await hconn.execute(
        text("SELECT pg_advisory_lock(:lid)"), {"lid": migrate._PG_MIGRATION_LOCK_ID}
    )
    await hconn.commit()
    await asyncio.to_thread(command.downgrade, cfg, "015_subscribe_rate_limit")
    os.environ["MIGRATION_PG_LOCK_TIMEOUT_SEC"] = "1"
    try:
        t0 = time.monotonic()
        with pytest.raises(RuntimeError, match="advisory lock"):
            await migrate.run_upgrade_locked(pg_url, revision="head")
        assert time.monotonic() - t0 < 15.0
    finally:
        os.environ.pop("MIGRATION_PG_LOCK_TIMEOUT_SEC", None)
        await hconn.execute(
            text("SELECT pg_advisory_unlock(:lid)"), {"lid": migrate._PG_MIGRATION_LOCK_ID}
        )
        await hconn.commit()
        await hconn.close()
        await holder.dispose()
        await asyncio.to_thread(command.upgrade, cfg, "head")
