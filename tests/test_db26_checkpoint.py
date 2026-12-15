"""DB-26/BLIND-12: WAL checkpoint helper under the write lock, PASSIVE default,
journal_size_limit connection hook, and large-log/busy warnings."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import text

from database.engine import Database


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeConn:
    def __init__(self, row, stmts=None):
        self._row = row
        self._stmts = stmts

    async def execute(self, stmt, *_a, **_kw):
        if self._stmts is not None:
            self._stmts.append(str(stmt))
        if "wal_checkpoint" in str(stmt):
            return _FakeResult(self._row)
        return _FakeResult(None)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


class _SpyLock:
    def __init__(self):
        self.entered = 0
        self._lock = asyncio.Lock()

    async def __aenter__(self):
        self.entered += 1
        await self._lock.__aenter__()
        return self

    async def __aexit__(self, *a):
        return await self._lock.__aexit__(*a)


async def test_db26_checkpoint_concurrent_with_writes_no_locked(tmp_path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'ck.db').as_posix()}", run_migrations=True)
    await db.connect()
    errors: list[Exception] = []
    stop = asyncio.Event()

    async def writer(wid: int) -> None:
        i = 0
        while not stop.is_set():
            try:
                async with db.session(write=True) as ses:
                    await ses.execute(
                        text("INSERT INTO meta_state (key, value) VALUES (:k, 'v')"),
                        {"k": f"k{wid}-{i}"},
                    )
                i += 1
            except Exception as exc:
                errors.append(exc)
            await asyncio.sleep(0.001)

    async def checkpointer() -> None:
        while not stop.is_set():
            try:
                await db.checkpoint_wal()
            except Exception as exc:
                errors.append(exc)
            await asyncio.sleep(0.001)

    tasks = [asyncio.create_task(writer(w)) for w in range(4)]
    tasks.append(asyncio.create_task(checkpointer()))
    await asyncio.sleep(1.0)
    stop.set()
    await asyncio.gather(*tasks)
    await db.close()
    assert errors == []
    assert not any("database is locked" in str(e) for e in errors)


async def test_db26_helper_takes_write_lock_and_noop_on_pg(tmp_path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'lk.db').as_posix()}", run_migrations=True)
    await db.connect()
    spy = _SpyLock()
    db._write_lock = spy
    counters = await db.checkpoint_wal()
    assert spy.entered == 1  # acquired the SAME application write lock
    assert counters is not None and set(counters) == {"busy", "log", "checkpointed"}
    await db.close()

    # PostgreSQL: no SQLite write lock -> no-op (no connection attempted).
    pg = Database("postgresql+asyncpg://u:p@h/db", run_migrations=False)
    assert pg._write_lock is None
    assert await pg.checkpoint_wal() is None

    # In-memory SQLite: nothing to checkpoint.
    mem = Database("sqlite+aiosqlite:///:memory:", run_migrations=True)
    await mem.connect()
    assert await mem.checkpoint_wal() is None
    await mem.close()


async def test_db26_hook_sets_journal_size_limit_every_connection(tmp_path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'jsl.db').as_posix()}", run_migrations=True)
    await db.connect()
    async with db.engine.connect() as conn:
        v1 = await conn.scalar(text("PRAGMA journal_size_limit"))
    await db.engine.dispose()  # force a brand-new DBAPI connection -> hook fires again
    async with db.engine.connect() as conn:
        v2 = await conn.scalar(text("PRAGMA journal_size_limit"))
    await db.close()
    assert v1 == 67108864
    assert v2 == 67108864


async def test_db26_warns_on_large_log_and_busy_without_raising(tmp_path, monkeypatch) -> None:
    import database.engine as eng_mod

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'wn.db').as_posix()}", run_migrations=True)
    await db.connect()
    warnings: list[str] = []
    monkeypatch.setattr(
        eng_mod,
        "log",
        SimpleNamespace(
            debug=lambda *a, **k: None,
            warning=lambda event, **k: warnings.append(event),
        ),
    )

    db.engine = SimpleNamespace(connect=lambda: _FakeConn((0, 20000, 5)), dispose=AsyncMock())
    counters = await db.checkpoint_wal()
    assert counters == {"busy": 0, "log": 20000, "checkpointed": 5}
    assert "wal_log_large_possible_stuck_reader" in warnings

    warnings.clear()
    db.engine = SimpleNamespace(connect=lambda: _FakeConn((1, 100, 0)), dispose=AsyncMock())
    counters = await db.checkpoint_wal()
    assert counters is not None and counters["busy"] == 1
    assert "wal_checkpoint_incomplete" in warnings
    await db.close()


async def test_db26_truncate_opt_in_bounded_timeout_under_lock(tmp_path, monkeypatch) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'tr.db').as_posix()}", run_migrations=True)
    await db.connect()
    stmts: list[str] = []
    db.engine = SimpleNamespace(connect=lambda: _FakeConn((0, 0, 0), stmts), dispose=AsyncMock())
    spy = _SpyLock()
    db._write_lock = spy
    await db.checkpoint_wal(truncate=True)
    assert spy.entered == 1
    assert any("wal_checkpoint(TRUNCATE)" in s for s in stmts)
    assert any("busy_timeout=2000" in s for s in stmts)  # short bounded timeout
    assert any("busy_timeout=30000" in s for s in stmts)  # restored afterwards
    await db.close()
