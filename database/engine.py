"""Async engine factory + Alembic migration runner (dual dialect)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import structlog
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import event, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from utils.logging_config import mask_url_credentials

log = structlog.get_logger(__name__)

# Single canonical definition of the PostgreSQL migration advisory-lock id (DB-31).
# database.migrate imports this; do not duplicate the constant elsewhere.
_PG_MIGRATION_LOCK_ID = 742819401

# WAL checkpoint tuning (DB-26/BLIND-12).
_WAL_JOURNAL_SIZE_LIMIT = 67108864  # 64 MiB cap applied on WAL reset
_WAL_TRUNCATE_BUSY_MS = 2000  # short bounded timeout for the explicit truncate opt-in
_WAL_LARGE_LOG_FRAMES = 10000  # ~40 MiB at 4 KiB/page -> warn about a likely stuck reader


def normalize_dsn(dsn: str) -> str:
    """Force async drivers."""
    if dsn.startswith("postgres://"):
        return "postgresql+asyncpg://" + dsn[len("postgres://") :]
    if dsn.startswith("postgresql://") and "+asyncpg" not in dsn:
        return "postgresql+asyncpg://" + dsn[len("postgresql://") :]
    if dsn.startswith("sqlite://") and "+aiosqlite" not in dsn:
        return "sqlite+aiosqlite://" + dsn[len("sqlite://") :]
    return dsn


def _sqlite_file_path(url: URL) -> Path | None:
    if url.get_backend_name() != "sqlite":
        return None
    db_name = url.database or ""
    if not db_name or db_name == ":memory:":
        return None
    if db_name.startswith("file:"):
        raw = db_name[len("file:") :].split("?", 1)[0]
        if not raw or raw == ":memory:":
            return None
        return Path(raw)
    return Path(db_name)


class Database:
    def __init__(
        self,
        dsn: str,
        echo: bool = False,
        run_migrations: bool = True,
        settings: Any = None,
        metrics: Any = None,
    ) -> None:
        self.dsn = normalize_dsn(dsn)
        self.echo = echo
        self.run_migrations = run_migrations
        self.settings = settings
        self.metrics = metrics
        self.engine: AsyncEngine | None = None
        self.session_factory: async_sessionmaker[AsyncSession] | None = None
        self._write_lock: asyncio.Lock | None = (
            asyncio.Lock() if self.dsn.startswith("sqlite") else None
        )

    def _cfg(self, attr: str, default: Any) -> Any:
        return getattr(self.settings, attr, default) if self.settings is not None else default

    async def connect(self, retries: int = 5, delay: float = 2.0) -> None:
        url = make_url(self.dsn)
        masked_dsn = url.render_as_string(hide_password=True)
        is_sqlite = url.get_backend_name() == "sqlite"
        sqlite_path = _sqlite_file_path(url)
        if sqlite_path is not None:
            sqlite_path.parent.mkdir(parents=True, exist_ok=True)

        engine_kwargs: dict[str, Any] = {"echo": self.echo, "pool_pre_ping": True}
        if not is_sqlite:
            stmt_timeout_ms = int(self._cfg("db_statement_timeout_ms", 30000))
            engine_kwargs.update(
                pool_size=int(self._cfg("db_pool_size", 10)),
                max_overflow=int(self._cfg("db_max_overflow", 5)),
                pool_timeout=float(self._cfg("db_pool_timeout_sec", 30)),
                pool_recycle=int(self._cfg("db_pool_recycle_sec", 1800)),
                connect_args={
                    "command_timeout": stmt_timeout_ms / 1000.0,
                    "server_settings": {"statement_timeout": str(stmt_timeout_ms)},
                },
            )

        self.engine = create_async_engine(self.dsn, **engine_kwargs)
        if is_sqlite:
            busy_ms = int(self._cfg("db_busy_timeout_ms", 30000))
            wal_pages = int(self._cfg("db_wal_autocheckpoint_pages", 1000))

            # WAL + synchronous=NORMAL trades minimal power-loss durability window
            # for high concurrent throughput; foreign_keys=ON enforces FK integrity.
            @event.listens_for(self.engine.sync_engine, "connect")
            def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
                cursor = dbapi_conn.cursor()
                try:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=NORMAL")
                    cursor.execute(f"PRAGMA busy_timeout={busy_ms}")
                    cursor.execute("PRAGMA foreign_keys=ON")
                    cursor.execute(f"PRAGMA wal_autocheckpoint={wal_pages}")
                    # Cap the WAL file size on reset (BLIND-12). journal_size_limit only
                    # truncates the WAL when it is RESET (checkpointed back to the start);
                    # it does NOT bound growth while an old reader snapshot still holds
                    # frames, so a stuck reader can grow -wal past this cap.
                    cursor.execute(f"PRAGMA journal_size_limit={_WAL_JOURNAL_SIZE_LIMIT}")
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
                log.warning(
                    "db_connect_retry",
                    attempt=attempt,
                    dsn=masked_dsn,
                    error=mask_url_credentials(str(exc)),
                )
                if attempt + 1 < retries:
                    await asyncio.sleep(delay)
        else:
            if self.engine is not None:
                with contextlib.suppress(Exception):
                    await self.engine.dispose()
                self.engine = None
            self.session_factory = None
            raise RuntimeError(
                f"cannot connect to database ({masked_dsn}): "
                f"{mask_url_credentials(str(last_exc))}"
            )

        if self.run_migrations:
            try:
                await self._run_migrations_locked(sqlite_path)
            except Exception as exc:
                rev_info = await self._revision_info()
                log.error(
                    "db_migration_failed",
                    dsn=masked_dsn,
                    current_revision=rev_info.get("current"),
                    head_revision=rev_info.get("head"),
                    error=mask_url_credentials(str(exc)),
                )
                raise
        else:
            rev_info = await self._revision_info()
            cur_rev = rev_info.get("current")
            head_rev = rev_info.get("head")
            if cur_rev is not None and head_rev is not None and cur_rev != head_rev:
                if self.engine is not None:
                    with contextlib.suppress(Exception):
                        await self.engine.dispose()
                    self.engine = None
                self.session_factory = None
                raise RuntimeError(
                    f"database schema revision {cur_rev} does not match head {head_rev}; "
                    "run python -m database.migrate upgrade"
                )
        log.info("db_connected", dsn=masked_dsn)

    async def _revision_info(self) -> dict[str, str | None]:
        info: dict[str, str | None] = {"current": None, "head": None}
        with contextlib.suppress(Exception):
            cfg = self._alembic_config(self.dsn)
            info["head"] = ScriptDirectory.from_config(cfg).get_current_head()
        if self.engine is not None:
            with contextlib.suppress(Exception):
                async with self.engine.connect() as conn:
                    info["current"] = await conn.run_sync(
                        lambda sync_conn: MigrationContext.configure(
                            sync_conn
                        ).get_current_revision()
                    )
        return info

    async def _run_migrations_locked(self, sqlite_path: Path | None) -> None:
        from database.migrate import run_upgrade_locked

        await run_upgrade_locked(self.dsn, revision="head")

    @staticmethod
    def _alembic_config(dsn: str) -> AlembicConfig:
        cfg = AlembicConfig(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
        cfg.attributes["configure_logger"] = False
        cfg.set_main_option("sqlalchemy.url", dsn.replace("%", "%%"))
        return cfg

    @staticmethod
    def _run_migrations(dsn: str, revision: str = "head") -> None:
        cfg = Database._alembic_config(dsn)
        command.upgrade(cfg, revision)

    @asynccontextmanager
    async def session(self, *, write: bool = False) -> AsyncIterator[AsyncSession]:
        if self.session_factory is None:
            raise RuntimeError("database is not connected")
        lock_cm: Any = (
            self._write_lock
            if (write and self._write_lock is not None)
            else contextlib.nullcontext()
        )
        async with lock_cm:
            t0 = time.monotonic()
            async with self.session_factory() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
                finally:
                    if write:
                        elapsed_ms = (time.monotonic() - t0) * 1000.0
                        if self.metrics is not None and hasattr(self.metrics, "set_gauge"):
                            with contextlib.suppress(Exception):
                                self.metrics.set_gauge("db_write_tx_duration_ms", elapsed_ms)
                        if elapsed_ms > 2000.0:
                            if self.metrics is not None and hasattr(self.metrics, "inc"):
                                with contextlib.suppress(Exception):
                                    self.metrics.inc("slow_write_tx")
                            log.warning("slow_write_tx", duration_ms=round(elapsed_ms, 1))

    @asynccontextmanager
    async def session_ro(self) -> AsyncIterator[AsyncSession]:
        """Read-only session without implicit commit."""
        if self.session_factory is None:
            raise RuntimeError("database is not connected")
        async with self.session_factory() as session:
            yield session

    async def checkpoint_wal(self, *, truncate: bool = False) -> dict[str, int] | None:
        """Checkpoint the SQLite WAL under the application write lock (DB-26/BLIND-12).

        No-op on PostgreSQL and for an in-memory SQLite DB. Defaults to PASSIVE, which
        never blocks and returns ``(busy, log, checkpointed)`` counters; these are logged
        at debug, with a warning when the checkpoint could not complete or the WAL log is
        large (a likely stuck reader). The result is never discarded. A truncating
        checkpoint is an explicit opt-in under the same lock with a short bounded busy
        timeout — never the default.
        """
        lock = self._write_lock
        eng = self.engine
        if lock is None or eng is None or ":memory:" in self.dsn:
            return None
        busy_ms = int(self._cfg("db_busy_timeout_ms", 30000))
        mode = "TRUNCATE" if truncate else "PASSIVE"
        async with lock, eng.connect() as conn:
            if truncate:
                await conn.execute(text(f"PRAGMA busy_timeout={_WAL_TRUNCATE_BUSY_MS}"))
            result = await conn.execute(text(f"PRAGMA wal_checkpoint({mode})"))
            row = result.first()
            if truncate:
                await conn.execute(text(f"PRAGMA busy_timeout={busy_ms}"))
        if row is None:
            return None
        counters = {"busy": int(row[0]), "log": int(row[1]), "checkpointed": int(row[2])}
        log.debug("wal_checkpoint", mode=mode.lower(), **counters)
        if counters["busy"]:
            log.warning("wal_checkpoint_incomplete", mode=mode.lower(), **counters)
        if counters["log"] > _WAL_LARGE_LOG_FRAMES:
            log.warning(
                "wal_log_large_possible_stuck_reader",
                log_frames=counters["log"],
                approx_mb=round(counters["log"] * 4096 / (1024 * 1024), 1),
            )
        return counters

    async def close(self) -> None:
        if self.engine is not None:
            await self.engine.dispose()

            self.engine = None
            self.session_factory = None
