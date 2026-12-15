"""Telegram subscriber repository (chat ids opted in via /subscribe).

DB-29: ``add`` is a dialect-aware atomic upsert — a concurrent double subscribe
on PostgreSQL used to raise IntegrityError from the get-then-add pattern.

DB-33: rate-limit accounting is ATOMIC and ATTEMPT-FIRST: ``record_failure``
persists the attempt and derives the lock decision inside the SAME write
transaction, so parallel updates cannot bypass the per-user limit. A GLOBAL
failure bound lives alongside the per-user bound using the same table and the
same ``cleanup`` window (no schema change; no new required setting — bounds are
read defensively from settings with conservative defaults).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import SubscribeAttemptRow, TelegramSubscriberRow

#: Conservative fallbacks when the settings object lacks the knobs (DB-33):
#: a burst of 5 failures per user or 100 failures globally within 15 minutes
#: locks further /subscribe attempts.
DEFAULT_SUBSCRIBE_FAIL_LIMIT = 5
DEFAULT_SUBSCRIBE_GLOBAL_FAIL_LIMIT = 100
DEFAULT_SUBSCRIBE_FAIL_WINDOW_SEC = 900.0


def _int_setting(settings: Any, name: str, default: int) -> int:
    """Read an int setting defensively; malformed/missing values fall back."""
    raw = getattr(settings, name, None) if settings is not None else None
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _float_setting(settings: Any, name: str, default: float) -> float:
    """Read a float setting defensively; malformed/missing values fall back."""
    raw = getattr(settings, name, None) if settings is not None else None
    try:
        value = float(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default
    return value if value > 0.0 else default


class TelegramSubscriberRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, chat_id: int, username: str = "") -> TelegramSubscriberRow:
        """Idempotent subscribe: refresh the username if already present.

        DB-29: single-statement dialect-aware upsert instead of get-then-add, so
        two concurrent /subscribe commands on PostgreSQL leave exactly one row
        and never raise IntegrityError.
        """
        chat_id = int(chat_id)
        username = username or ""
        dialect_name = self.session.get_bind().dialect.name
        if dialect_name == "postgresql":
            stmt = pg_insert(TelegramSubscriberRow).values(
                chat_id=chat_id, username=username
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[TelegramSubscriberRow.chat_id],
                set_={"username": stmt.excluded.username},
            )
        elif dialect_name == "sqlite":
            stmt = sqlite_insert(TelegramSubscriberRow).values(
                chat_id=chat_id, username=username
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[TelegramSubscriberRow.chat_id],
                set_={"username": stmt.excluded.username},
            )
        else:  # pragma: no cover - only SQLite and PostgreSQL are supported
            raise NotImplementedError(f"unsupported dialect: {dialect_name}")
        await self.session.execute(stmt)
        await self.session.flush()
        row = await self.session.get(TelegramSubscriberRow, chat_id)
        assert row is not None  # just upserted inside this transaction
        pending = self.session.new | self.session.dirty | self.session.deleted
        if row not in pending:
            # Re-read so a previously loaded (identity-mapped) instance reflects
            # the username written by the raw upsert statement.
            await self.session.refresh(row)
        return row

    async def remove(self, chat_id: int) -> bool:
        row = await self.session.get(TelegramSubscriberRow, chat_id)
        if row is None:
            return False
        await self.session.delete(row)
        await self.session.flush()
        return True

    async def list_chat_ids(self) -> list[int]:
        rows = await self.session.scalars(
            select(TelegramSubscriberRow.chat_id).order_by(TelegramSubscriberRow.chat_id)
        )
        return list(rows)


class SubscribeRateLimitRepository:
    """Restart-safe /subscribe failure accounting (F-30, DB-33).

    All queries count rows in the *current* transaction, so when
    ``record_failure`` is called concurrently each caller observes the row it
    just flushed: ten racing failures for one user lock at the configured bound
    instead of all reading a stale pre-insert count. Attempts survive restarts
    because they live in the ``subscribe_attempts`` table.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _params(
        self,
        settings: Any,
        limit: int | None,
        global_limit: int | None,
        window_sec: float | None,
    ) -> tuple[int, int, float]:
        win = (
            window_sec
            if window_sec is not None
            else _float_setting(
                settings, "subscribe_fail_window_sec", DEFAULT_SUBSCRIBE_FAIL_WINDOW_SEC
            )
        )
        per_user = (
            limit
            if limit is not None
            else _int_setting(settings, "subscribe_fail_limit", DEFAULT_SUBSCRIBE_FAIL_LIMIT)
        )
        glob = (
            global_limit
            if global_limit is not None
            else _int_setting(
                settings,
                "subscribe_fail_global_limit",
                DEFAULT_SUBSCRIBE_GLOBAL_FAIL_LIMIT,
            )
        )
        return per_user, glob, win

    async def _count_total(self, cutoff: datetime) -> int:
        res = await self.session.execute(
            select(func.count(SubscribeAttemptRow.id)).where(
                SubscribeAttemptRow.ts >= cutoff
            )
        )
        return int(res.scalar() or 0)

    async def _count_chat(self, chat_id: int, cutoff: datetime) -> int:
        return int(
            await self.session.scalar(
                select(func.count(SubscribeAttemptRow.id)).where(
                    SubscribeAttemptRow.chat_id == int(chat_id),
                    SubscribeAttemptRow.ts >= cutoff,
                )
            )
            or 0
        )

    async def is_locked(
        self,
        chat_id: int,
        limit: int = 5,
        window_sec: float = 900.0,
        *,
        settings: Any = None,
        global_limit: int | None = None,
    ) -> bool:
        """True when the per-user OR the global failure bound is reached.

        The legacy positional ``(limit=5, window_sec=900)`` contract is kept;
        passing them explicitly overrides the settings-derived defaults.
        """
        per_user, glob, win = self._params(settings, limit, global_limit, window_sec)
        cutoff = datetime.now(UTC) - timedelta(seconds=win)
        if await self._count_chat(chat_id, cutoff) >= per_user:
            return True
        return await self._count_total(cutoff) >= glob

    async def record_failure(
        self,
        chat_id: int,
        *,
        settings: Any = None,
        limit: int | None = None,
        global_limit: int | None = None,
        window_sec: float | None = None,
    ) -> bool:
        """Atomically persist one failed attempt and return the lock decision.

        DB-33: attempt-first — the INSERT and both COUNTs run inside the
        caller's single write transaction, so every racing handler sees its own
        persisted row when deriving the decision, and the returned flag lets the
        handler answer with the locked text immediately (without waiting for the
        next request to re-check).
        """
        per_user, glob, win = self._params(settings, limit, global_limit, window_sec)
        self.session.add(SubscribeAttemptRow(chat_id=int(chat_id), ts=datetime.now(UTC)))
        await self.session.flush()
        cutoff = datetime.now(UTC) - timedelta(seconds=win)
        if await self._count_chat(int(chat_id), cutoff) >= per_user:
            return True
        return await self._count_total(cutoff) >= glob

    async def cleanup(self, older_than_sec: float = 900.0) -> int:
        cutoff = datetime.now(UTC) - timedelta(seconds=older_than_sec)
        res = await self.session.execute(
            delete(SubscribeAttemptRow).where(SubscribeAttemptRow.ts < cutoff)
        )
        return int(getattr(res, "rowcount", 0) or 0)
