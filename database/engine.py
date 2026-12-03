"""Async engine factory + Alembic migration runner (dual dialect)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import structlog
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

log = structlog.get_logger(__name__)


def normalize_dsn(dsn: str) -> str:
    """Force async drivers."""
    if dsn.startswith("postgres://"):
        return "postgresql+asyncpg://" + dsn[len("postgres://") :]
    if dsn.startswith("postgresql://") and "+asyncpg" not in dsn:
        return "postgresql+asyncpg://" + dsn[len("postgresql://") :]
    if dsn.startswith("sqlite://") and "+aiosqlite" not in dsn:
        return "sqlite+aiosqlite://" + dsn[len("sqlite://") :]
    return dsn


class Database:
    def __init__(self, dsn: str, echo: bool = False, run_migrations: bool = True) -> None:
        self.dsn = normalize_dsn(dsn)
        self.echo = echo
        self.run_migrations = run_migrations
        self.engine: AsyncEngine | None = None
        self.session_factory: async_sessionmaker[AsyncSession] | None = None

    async def connect(self, retries: int = 5, delay: float = 2.0) -> None:
        if self.dsn.startswith("sqlite") and ":memory:" not in self.dsn:
            # ensure parent dir for file-based sqlite
            path = self.dsn.split("///")[-1]
            if path and path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_async_engine(self.dsn, echo=self.echo, pool_pre_ping=True)
        if self.dsn.startswith("sqlite"):
            # WAL + busy_timeout: concurrent writers (scanner, discord,
            # telegram senders, DLQ replay) must not hit "database is locked".
            @event.listens_for(self.engine.sync_engine, "connect")
            def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
                cursor = dbapi_conn.cursor()
                try:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=NORMAL")
                    cursor.execute("PRAGMA busy_timeout=5000")
                finally:
                    cursor.close()

        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)
        last_exc: BaseException | None = None
        for attempt in range(retries):
            try:
                async with self.engine.connect():
                    pass
                break
            except Exception as exc:
                last_exc = exc
                log.warning("db_connect_retry", attempt=attempt, error=str(exc))
                await asyncio.sleep(delay)
        else:
            raise RuntimeError(f"cannot connect to database: {last_exc}")
        if self.run_migrations:
            await asyncio.to_thread(self._run_migrations, self.dsn)
        log.info("db_connected", dsn=self.dsn.split("@")[-1])

    @staticmethod
    def _run_migrations(dsn: str) -> None:
        cfg = AlembicConfig(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
        cfg.attributes["configure_logger"] = False
        cfg.set_main_option("sqlalchemy.url", dsn.replace("%", "%%"))
        command.upgrade(cfg, "head")

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        if self.session_factory is None:
            raise RuntimeError("database is not connected")
        async with self.session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def close(self) -> None:
        if self.engine is not None:
            await self.engine.dispose()
            self.engine = None
            self.session_factory = None
