"""DB-29/DB-33 regression tests: atomic subscriber upsert and atomic attempt-first
per-user + global subscribe rate limiting."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
from aiogram.types import Chat, User
from sqlalchemy import func, select

from config.settings import Settings
from database.engine import Database
from database.orm import SubscribeAttemptRow, TelegramSubscriberRow
from database.repositories.telegram import TelegramSubscriberRepository
from notify.telegram_bot import build_dispatcher


def _handler(dp):
    return next(h.callback for h in dp.message.handlers if h.callback.__name__ == "cmd_subscribe")


def _make_msg(uid: int, replies: list[str]):
    return SimpleNamespace(
        chat=Chat(id=uid, type="private"),
        from_user=User(id=uid, is_bot=False, first_name="U"),
        answer=lambda txt, **_kw: replies.append(txt) or asyncio.sleep(0),
        delete=lambda: asyncio.sleep(0),
    )


async def test_db29_subscribe_upsert_idempotent(session) -> None:
    repo = TelegramSubscriberRepository(session)
    r1 = await repo.add(777, username="alice")
    assert r1.chat_id == 777 and r1.username == "alice"
    r2 = await repo.add(777, username="alice2")
    assert r2.username == "alice2"
    r3 = await repo.add(777, username="")  # empty username keeps the stored one
    assert r3.username == "alice2"
    assert await session.scalar(select(func.count(TelegramSubscriberRow.chat_id))) == 1


async def test_db33_concurrent_failures_bounded(tmp_path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'rl.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        s = Settings(_env_file=None, database_url=db.dsn, telegram_subscribe_secret="goodsecret")
        dp = build_dispatcher(s, SimpleNamespace(db=db, notifiers=[]))
        handler = _handler(dp)
        replies: list[str] = []
        await asyncio.gather(
            *(handler(_make_msg(555, replies), SimpleNamespace(args="bad")) for _ in range(10))
        )
        async with db.session() as ses:
            cnt = await ses.scalar(
                select(func.count(SubscribeAttemptRow.id)).where(SubscribeAttemptRow.chat_id == 555)
            )
        # At most the configured per-user number (5) is recorded before the lock engages.
        assert int(cnt or 0) <= 5
        assert any("Слишком много" in r for r in replies)
    finally:
        await db.close()


async def test_db33_global_bound_many_distinct_users(tmp_path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'gl.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        s = Settings(_env_file=None, database_url=db.dsn, telegram_subscribe_secret="goodsecret")
        object.__setattr__(s, "telegram_subscribe_global_max_attempts", 3)
        try:
            dp = build_dispatcher(s, SimpleNamespace(db=db, notifiers=[]))
            handler = _handler(dp)
            replies: list[str] = []
            for uid in (1, 2, 3):
                await handler(_make_msg(uid, replies), SimpleNamespace(args="bad"))
            # A 4th distinct user is locked by the GLOBAL bound (per-user count is 0).
            await handler(_make_msg(4, replies), SimpleNamespace(args="bad"))
            assert "Слишком много" in replies[-1]
            async with db.session() as ses:
                total = await ses.scalar(select(func.count(SubscribeAttemptRow.id)))
            assert int(total or 0) == 3  # bounded: the locked 4th attempt is not stored
        finally:
            object.__delattr__(s, "telegram_subscribe_global_max_attempts")
    finally:
        await db.close()


@pytest.mark.slow
async def test_db29_duplicate_subscribe_pg_one_row() -> None:
    pg_url = os.environ.get("TEST_POSTGRES_URL", "")
    if not pg_url:
        pytest.skip("PostgreSQL 16 unavailable (set TEST_POSTGRES_URL to run PG16 subscribe E2E)")
    db = Database(pg_url, run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            await TelegramSubscriberRepository(ses).remove(888001)

        async def sub(username: str) -> None:
            async with db.session(write=True) as ses:
                await TelegramSubscriberRepository(ses).add(888001, username=username)

        await asyncio.gather(sub("u1"), sub("u2"))
        async with db.session() as ses:
            cnt = await ses.scalar(
                select(func.count(TelegramSubscriberRow.chat_id)).where(
                    TelegramSubscriberRow.chat_id == 888001
                )
            )
        assert int(cnt or 0) == 1
    finally:
        async with db.session(write=True) as ses:
            await TelegramSubscriberRepository(ses).remove(888001)
        await db.close()
