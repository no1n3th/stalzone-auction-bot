"""Telegram subscriber repository (chat ids opted in via /subscribe)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import TelegramSubscriberRow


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
