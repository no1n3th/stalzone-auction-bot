"""DB-24/27/28/32 regression tests: startup claim release + ordering, atomic meta upsert,
escaped case-insensitive prefix LIKE, and partial-index usage verified via EXPLAIN."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.dialects import postgresql, sqlite

from database.orm import MetaStateRow, SentLotRow
from database.repositories.misc import (
    DLQRepository,
    MetaStateRepository,
    SentLotsRepository,
    _prefix_like,
)


async def test_db24_fresh_unconfirmed_claim_released_at_startup(session) -> None:
    repo = SentLotsRepository(session, cooldown_min=30)
    assert await repo.try_claim("fresh", "y5vw", 100.0) is True
    # A one-second-old claim must be released (old age-threshold code kept it).
    await session.execute(
        update(SentLotRow)
        .where(SentLotRow.signature == "fresh")
        .values(created_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    assert await repo.release_unconfirmed(older_than_sec=60) == 1
    assert await repo.sent_set(["fresh"]) == set()

    # Confirmed claims (queued / published) are never weakened.
    assert await repo.try_claim("q", "y5vw", 100.0) is True
    await repo.mark_queued("q")
    assert await repo.try_claim("p", "y5vw", 100.0) is True
    await repo.mark_published("p")
    assert await repo.release_unconfirmed(older_than_sec=60) == 0
    assert "q" in await repo.sent_set(["q"])
    assert "p" in await repo.sent_set(["p"])


async def test_db24_release_completes_before_producer_tasks(tmp_path, monkeypatch) -> None:
    from config.settings import Settings
    from utils.container import AppContainer

    order: list[str] = []
    orig_release = SentLotsRepository.release_unconfirmed

    async def spy_release(self, older_than_sec: int = 60) -> int:
        n = await orig_release(self, older_than_sec)
        order.append("release_done")
        return n

    monkeypatch.setattr(SentLotsRepository, "release_unconfirmed", spy_release)

    orig_create = asyncio.create_task

    def spy_create(coro, *, name=None, **kw):
        order.append(f"task:{name}")
        return orig_create(coro, name=name, **kw)

    monkeypatch.setattr(asyncio, "create_task", spy_create)

    s = Settings(
        _env_file=None,
        client_id="cid",
        client_secret="csec",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'spy.db'}",
        artifacts_config_path="config/artifacts.yaml",
        seasons_config_path="config/seasons.yaml",
        items_db_path=str(tmp_path / "items.json"),
        metrics_enabled=False,
        discord_webhook_url="",
        telegram_bot_token="",
    )
    c = AppContainer(s)
    await c.start(with_workers=True)
    try:
        assert "release_done" in order
        assert "task:scheduler" in order
        assert "task:fresh_lots" in order
        assert order.index("release_done") < order.index("task:scheduler")
        assert order.index("release_done") < order.index("task:fresh_lots")
    finally:
        # Workers are still pending (no yield after creation): cancel before they run.
        for t in c.worker_tasks:
            t.cancel()
        await asyncio.gather(*c.worker_tasks, return_exceptions=True)
        await c.stop()


async def test_db27_meta_set_upsert_updates_without_duplicate(session) -> None:
    repo = MetaStateRepository(session)
    await repo.set("k", "v1")
    await repo.set("k", "v2")
    assert await repo.get("k") == "v2"
    assert await session.scalar(select(func.count(MetaStateRow.key))) == 1


async def test_db28_prefix_escapes_wildcards_and_folds_case(session) -> None:
    repo = MetaStateRepository(session)
    await repo.set("invalid_a:4:0", "1")
    await repo.set("invalidXx", "2")  # '_' must not act as a single-char wildcard
    await repo.set("INVALID_b:4:0", "3")  # case-insensitive match on both dialects
    await repo.set("invalid%c", "4")  # literal '%' in the key
    keys = await repo.invalidated_keys(prefix="invalid_")
    assert "invalid_a:4:0" in keys
    assert "INVALID_b:4:0" in keys
    assert "invalidXx" not in keys
    pct = await repo.invalidated_keys(prefix="invalid%")
    assert "invalid%c" in pct
    assert "invalid_a:4:0" not in pct


def test_db28_prefix_like_compiles_escape_on_both_dialects() -> None:
    expr = _prefix_like(MetaStateRow.key, "invalid_")
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        sql = str(expr.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
        assert "ESCAPE" in sql
        assert "lower(" in sql
        assert "invalid\\_%" in sql


async def test_db32_due_uses_partial_index_sqlite(session, engine) -> None:
    captured: list[tuple[str, object]] = []

    def before(conn, cursor, statement, parameters, context, executemany):
        if "dlq" in statement and "SELECT" in statement.upper():
            captured.append((statement, parameters))

    sync_engine = engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", before)
    try:
        repo = DLQRepository(session)
        await repo.add("discord", {"x": 1})
        await session.flush()
        captured.clear()
        await repo.due(limit=5, channels=["discord"])
    finally:
        event.remove(sync_engine, "before_cursor_execute", before)
    assert captured
    stmt, params = captured[0]
    conn = await session.connection()
    res = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + stmt, params)
    plan = " ".join(str(r) for r in res.fetchall())
    assert "ix_dlq_due" in plan


@pytest.mark.slow
async def test_db27_concurrent_meta_set_pg_no_rollback() -> None:
    pg_url = os.environ.get("TEST_POSTGRES_URL", "")
    if not pg_url:
        pytest.skip("PostgreSQL 16 unavailable (set TEST_POSTGRES_URL to run PG16 meta upsert E2E)")
    from database.engine import Database

    db = Database(pg_url, run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            repo = MetaStateRepository(ses)
            for k in ("race_key", "caller_v1", "caller_v2"):
                await repo.delete(k)

        async def setter(val: str) -> None:
            async with db.session(write=True) as ses:
                repo = MetaStateRepository(ses)
                await repo.set("race_key", val)
                # A second write in the SAME caller transaction must survive (no rollback).
                await repo.set(f"caller_{val}", "ok")

        await asyncio.gather(setter("v1"), setter("v2"))
        async with db.session() as ses:
            repo = MetaStateRepository(ses)
            assert await repo.get("race_key") in {"v1", "v2"}
            assert await repo.get("caller_v1") == "ok"
            assert await repo.get("caller_v2") == "ok"
    finally:
        await db.close()


@pytest.mark.slow
async def test_db28_case_parity_and_db32_index_pg() -> None:
    pg_url = os.environ.get("TEST_POSTGRES_URL", "")
    if not pg_url:
        pytest.skip(
            "PostgreSQL 16 unavailable (set TEST_POSTGRES_URL to run PG16 prefix/index E2E)"
        )
    from database.engine import Database

    db = Database(pg_url, run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            repo = MetaStateRepository(ses)
            for k in ("invalid_a:4:0", "invalidXx", "INVALID_b:4:0"):
                await repo.delete(k)
            await repo.set("invalid_a:4:0", "1")
            await repo.set("invalidXx", "2")
            await repo.set("INVALID_b:4:0", "3")
            keys = await repo.invalidated_keys(prefix="invalid_")
            assert "invalid_a:4:0" in keys
            assert "INVALID_b:4:0" in keys
            assert "invalidXx" not in keys

        captured: list[tuple[str, object]] = []

        def before(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT") and "dlq" in statement:
                captured.append((statement, parameters))

        sync_engine = db.engine.sync_engine
        event.listen(sync_engine, "before_cursor_execute", before)
        try:
            async with db.session(write=True) as ses:
                repo = DLQRepository(ses)
                await repo.add("discord", {"x": 1})
                await ses.flush()
                captured.clear()
                await repo.due(limit=5, channels=["discord"])
        finally:
            event.remove(sync_engine, "before_cursor_execute", before)
        assert captured
        stmt, params = captured[0]
        async with db.session() as ses:
            conn = await ses.connection()
            res = await conn.exec_driver_sql("EXPLAIN " + stmt, params)
            plan = " ".join(str(r) for r in res.fetchall())
        assert "ix_dlq_due" in plan
    finally:
        await db.close()
