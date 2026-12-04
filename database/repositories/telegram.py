"""Telegram subscriber repository (chat ids opted in via /subscribe)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import SubscribeAttemptRow, TelegramSubscriberRow


class TelegramSubscriberRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(self, chat_id: int, username: str = "") -> TelegramSubscriberRow:
        """Idempotent subscribe: refresh the username if already present."""
        row = await self.session.get(TelegramSubscriberRow, chat_id)
        if row is None:
            row = TelegramSubscriberRow(chat_id=chat_id, username=username or "")
            self.session.add(row)
        elif username:
            row.username = username
        await self.session.flush()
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

    async def is_locked(self, chat_id: int, limit: int = 5, window_sec: float = 900.0) -> bool:
        cutoff = datetime.now(UTC) - timedelta(seconds=window_sec)
        cnt = int(
            await self.session.scalar(
                select(func.count(SubscribeAttemptRow.id)).where(
                    SubscribeAttemptRow.chat_id == int(chat_id),
                    SubscribeAttemptRow.ts >= cutoff,
                )
            )
            or 0
        )
        return cnt >= limit

    async def record_failure(self, chat_id: int) -> None:
        self.session.add(SubscribeAttemptRow(chat_id=int(chat_id), ts=datetime.now(UTC)))
        await self.session.flush()

    async def cleanup(self, older_than_sec: float = 900.0) -> int:
        cutoff = datetime.now(UTC) - timedelta(seconds=older_than_sec)
        res = await self.session.execute(
            delete(SubscribeAttemptRow).where(SubscribeAttemptRow.ts < cutoff)
        )
        return int(getattr(res, "rowcount", 0) or 0)
