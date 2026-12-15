"""Telegram subscriber repository (chat ids opted in via /subscribe)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import SubscribeAttemptRow, TelegramSubscriberRow


def _dialect_insert(session: AsyncSession) -> Any:
    bind = session.get_bind()
    name = bind.dialect.name if bind is not None else "sqlite"
    return (postgresql if name == "postgresql" else sqlite).insert


class TelegramSubscriberRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, chat_id: int, username: str = "") -> TelegramSubscriberRow:
        """Idempotent subscribe via atomic upsert (DB-29): refresh username if present.

        A non-empty username overwrites the stored one; an empty username keeps the
        existing value. ``subscribed_at`` is set on first insert only.
        """
        ins_fn = _dialect_insert(self.session)
        base = ins_fn(TelegramSubscriberRow).values(
            chat_id=int(chat_id), username=username or "", subscribed_at=datetime.now(UTC)
        )
        stmt = base.on_conflict_do_update(
            index_elements=["chat_id"],
            set_={
                "username": case(
                    (base.excluded.username != "", base.excluded.username),
                    else_=TelegramSubscriberRow.username,
                )
            },
        )
        await self.session.execute(stmt)
        row = await self.session.get(TelegramSubscriberRow, int(chat_id))
        assert row is not None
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
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _count(self, cutoff: datetime, chat_id: int | None) -> int:
        stmt = select(func.count(SubscribeAttemptRow.id)).where(SubscribeAttemptRow.ts >= cutoff)
        if chat_id is not None:
            stmt = stmt.where(SubscribeAttemptRow.chat_id == chat_id)
        return int(await self.session.scalar(stmt) or 0)

    async def is_locked(self, chat_id: int, limit: int = 5, window_sec: float = 900.0) -> bool:
        cutoff = datetime.now(UTC) - timedelta(seconds=window_sec)
        return await self._count(cutoff, int(chat_id)) >= limit

    async def record_failure(self, chat_id: int) -> None:
        self.session.add(SubscribeAttemptRow(chat_id=int(chat_id), ts=datetime.now(UTC)))
        await self.session.flush()

    async def record_and_check(
        self,
        chat_id: int,
        *,
        failed: bool,
        limit: int = 5,
        window_sec: float = 900.0,
        global_limit: int = 50,
    ) -> bool:
        """Atomic, attempt-first accounting in THIS write transaction (DB-33).

        The failure is recorded and the lock decision derived from the persisted
        post-record counts in the same transaction, so concurrent failures cannot
        bypass the limit (no read-session/write-session split). Recording is bounded:
        once the user OR the global population is locked, no further attempts are
        stored. Returns True when the user or the global population is locked.
        """
        cutoff = datetime.now(UTC) - timedelta(seconds=window_sec)
        user_cnt = await self._count(cutoff, int(chat_id))
        global_cnt = await self._count(cutoff, None)
        locked = user_cnt >= limit or global_cnt >= global_limit
        if failed and not locked:
            self.session.add(SubscribeAttemptRow(chat_id=int(chat_id), ts=datetime.now(UTC)))
            await self.session.flush()
            user_cnt += 1
            global_cnt += 1
            locked = user_cnt >= limit or global_cnt >= global_limit
        return locked

    async def cleanup(self, older_than_sec: float = 900.0) -> int:
        cutoff = datetime.now(UTC) - timedelta(seconds=older_than_sec)
        res = await self.session.execute(
            delete(SubscribeAttemptRow).where(SubscribeAttemptRow.ts < cutoff)
        )
        return int(getattr(res, "rowcount", 0) or 0)
