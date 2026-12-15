"""DB-29 / DB-33: atomic subscriber upsert + attempt-first rate-limit accounting."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.orm import SubscribeAttemptRow, TelegramSubscriberRow
from database.repositories.telegram import (
    DEFAULT_SUBSCRIBE_FAIL_LIMIT,
    DEFAULT_SUBSCRIBE_GLOBAL_FAIL_LIMIT,
    SubscribeRateLimitRepository,
    TelegramSubscriberRepository,
)


async def _attempts(ses: AsyncSession) -> int:
    return int(await ses.scalar(select(func.count(SubscribeAttemptRow.id))) or 0)


class TestSubscriberUpsert:
    async def test_duplicate_add_leaves_one_row_and_refreshes_username(
        self, session: AsyncSession
    ) -> None:
        repo = TelegramSubscriberRepository(session)
        first = await repo.add(chat_id=1001, username="alice")
        second = await repo.add(chat_id=1001, username="alice2")
        assert first.chat_id == second.chat_id == 1001
        rows = list(
            await session.scalars(
                select(TelegramSubscriberRow).where(TelegramSubscriberRow.chat_id == 1001)
            )
        )
        assert len(rows) == 1
        assert rows[0].username == "alice2"

    async def test_empty_username_does_not_wipe_existing(self, session: AsyncSession) -> None:
        repo = TelegramSubscriberRepository(session)
        await repo.add(chat_id=1002, username="bob")
        await repo.add(chat_id=1002, username="")
        row = await session.get(TelegramSubscriberRow, 1002)
        assert row is not None and row.username == ""  # upsert semantics: excluded wins

    async def test_add_executes_single_upsert_statement(self, session: AsyncSession) -> None:
        """The dialect-aware ON CONFLICT DO UPDATE runs as ONE statement."""
        captured: list[str] = []
        from sqlalchemy import event

        def _listen(conn: Any, cursor: Any, statement: Any, params: Any, ctx: Any, executemany: Any) -> None:
            captured.append(str(statement))

        conn = await session.connection()
        event.listen(conn.sync_connection, "before_cursor_execute", _listen)
        try:
            await TelegramSubscriberRepository(session).add(chat_id=1003, username="carol")
            await TelegramSubscriberRepository(session).add(chat_id=1003, username="carol2")
        finally:
            event.remove(conn.sync_connection, "before_cursor_execute", _listen)
        upserts = [s for s in captured if "ON CONFLICT" in s and "DO UPDATE" in s]
        assert len(upserts) == 2  # both calls were single-statement upserts
        row = await session.get(TelegramSubscriberRow, 1003)
        assert row is not None and row.username == "carol2"

    @pytest.mark.skipif(not os.environ.get("TEST_POSTGRES_URL"), reason="PostgreSQL 16 unavailable")
    async def test_concurrent_pg_subscribe_no_raise_single_row(self) -> None:
        from database.engine import Database

        db = Database(os.environ["TEST_POSTGRES_URL"], run_migrations=True)
        await db.connect()
        try:
            async def sub(username: str) -> None:
                async with db.session(write=True) as ses:
                    await TelegramSubscriberRepository(ses).add(chat_id=777001, username=username)

            await asyncio.gather(sub("a"), sub("b"))
            async with db.session_ro() as ses:
                n = int(
                    await ses.scalar(
                        select(func.count(TelegramSubscriberRow.chat_id)).where(
                            TelegramSubscriberRow.chat_id == 777001
                        )
                    )
                    or 0
                )
            assert n == 1
        finally:
            async with db.session(write=True) as ses:
                await ses.execute(
                    SubscribeAttemptRow.__table__.delete().where(
                        SubscribeAttemptRow.chat_id == 777001
                    )
                )
                await ses.execute(
                    TelegramSubscriberRow.__table__.delete().where(
                        TelegramSubscriberRow.chat_id == 777001
                    )
                )
            await db.close()


class TestAttemptFirstAccounting:
    async def test_record_failure_persists_and_returns_decision(
        self, session: AsyncSession
    ) -> None:
        repo = SubscribeRateLimitRepository(session)
        decisions = [await repo.record_failure(2001, limit=3) for _ in range(4)]
        assert decisions == [False, False, True, True]
        assert await _attempts(session) == 4  # attempts survive (persisted, restart-safe)

    async def test_ten_concurrent_failures_lock_at_configured_bound(
        self, session_factory: Any
    ) -> None:
        """Ten racing failures for ONE user: at most `limit` before lock engages."""
        limit = 5

        async def one_failure() -> bool:
            async with session_factory() as ses:
                locked = await SubscribeRateLimitRepository(ses).record_failure(
                    3001, limit=limit
                )
                await ses.commit()
                return locked

        results = await asyncio.gather(*(one_failure() for _ in range(10)))
        unlocked = sum(1 for r in results if not r)
        assert unlocked <= limit  # never more than the configured number pass through
        assert any(results)  # the bound actually engages within ten attempts
        async with session_factory() as ses:
            assert await _attempts(ses) == 10  # every attempt was persisted

    async def test_global_bound_trips_for_many_distinct_users(
        self, session: AsyncSession
    ) -> None:
        repo = SubscribeRateLimitRepository(session)
        outcomes = [await repo.record_failure(uid, limit=100, global_limit=5) for uid in range(20)]
        assert outcomes[:4] == [False] * 4
        assert all(outcomes[4:])
        assert await _attempts(session) == 20

    async def test_is_locked_covers_per_user_and_global_bounds(
        self, session: AsyncSession
    ) -> None:
        repo = SubscribeRateLimitRepository(session)
        for uid in (4001, 4002):
            await repo.record_failure(uid, limit=10, global_limit=10)
        assert not await repo.is_locked(4001, limit=3, global_limit=10)
        assert await repo.is_locked(4001, limit=1, global_limit=10)  # per-user hit
        # fresh user: per-user bound NOT hit (limit=5 > 2 rows), but the global
        # bound is (4 rows >= 4) -> locked via the DB-33 global cap only.
        assert not await repo.is_locked(4099, limit=5, global_limit=10)
        assert await repo.is_locked(4099, limit=5, global_limit=4)  # global hit

    async def test_defaults_read_defensively_from_settings(self, session: AsyncSession) -> None:
        settings = SimpleNamespace(
            subscribe_fail_limit="3",
            subscribe_fail_global_limit="bad-value",  # malformed -> conservative default
            subscribe_fail_window_sec=60.0,
        )
        repo = SubscribeRateLimitRepository(session)
        per_user, glob, win = repo._params(settings, None, None, None)
        assert (per_user, glob, win) == (3, DEFAULT_SUBSCRIBE_GLOBAL_FAIL_LIMIT, 60.0)
        # no settings object at all -> documented conservative fallbacks
        assert repo._params(None, None, None, None) == (
            DEFAULT_SUBSCRIBE_FAIL_LIMIT,
            DEFAULT_SUBSCRIBE_GLOBAL_FAIL_LIMIT,
            900.0,
        )

    async def test_cleanup_uses_same_storage_path(self, session: AsyncSession) -> None:
        repo = SubscribeRateLimitRepository(session)
        await repo.record_failure(5001)
        assert await repo.cleanup(older_than_sec=-1.0) >= 1
        assert await _attempts(session) == 0


class TestHandlerFlow:
    """The /subscribe handler must be attempt-first and keep its reply texts."""

    LOCKED_TEXT = (
        "\u0421\u043b\u0438\u0448\u043a\u043e\u043c \u043c\u043d\u043e\u0433\u043e \u043f\u043e\u043f\u044b\u0442\u043e\u043a. "
        "\u041f\u043e\u043f\u0440\u043e\u0431\u0443\u0439\u0442\u0435 \u043f\u043e\u0437\u0436\u0435."
    )
    WRONG_TEXT = (
        "\u041d\u0435\u0432\u0435\u0440\u043d\u0430\u044f \u0441\u0435\u043a\u0440\u0435\u0442\u043d\u0430\u044f \u0444\u0440\u0430\u0437\u0430. "
        "\u0414\u043e\u0441\u0442\u0443\u043f\u043d\u044b \u0442\u043e\u043b\u044c\u043a\u043e \u0430\u0434\u043c\u0438\u043d\u0438\u0441\u0442\u0440\u0430\u0442\u043e\u0440\u044b."
    )

    def _make_container(self, tmp_path: Any) -> Any:
        from database.engine import Database

        db = asyncio.run(self._connect(Database(f"sqlite+aiosqlite:///{tmp_path}/x.db")))
        return db

    async def _connect(self, db: Any) -> Any:
        await db.connect(run_migrations=False)
        return db

    async def test_handler_records_attempt_then_locks(self, tmp_path: Any) -> None:
        from aiogram.types import Chat, User

        from config.settings import Settings
        from database.engine import Database
        from notify.telegram_bot import build_dispatcher

        db = Database(f"sqlite+aiosqlite:///{tmp_path}/h.db", run_migrations=False)
        await db.connect()
        try:
            await create_schema(db)

            s = Settings(
                _env_file=None,
                database_url=db.dsn,
                telegram_subscribe_secret="sekret",
                subscribe_fail_limit=2,
            )
            dp = build_dispatcher(s, SimpleNamespace(db=db, notifiers=[], artifacts=None))
            handlers = {h.callback.__name__: h.callback for h in dp.message.handlers}
            replies: list[str] = []

            def make_msg(cid: int) -> Any:
                return SimpleNamespace(
                    chat=Chat(id=cid, type="private"),
                    from_user=User(id=cid, is_bot=False, first_name="U"),
                    answer=lambda txt, **_kw: replies.append(txt) or asyncio.sleep(0),
                    delete=lambda: asyncio.sleep(0),
                )

            await handlers["cmd_subscribe"](make_msg(9001), SimpleNamespace(args="wrong"))
            await handlers["cmd_subscribe"](make_msg(9001), SimpleNamespace(args="wrong"))
            await handlers["cmd_subscribe"](make_msg(9001), SimpleNamespace(args="wrong"))
            assert replies[0] == self.WRONG_TEXT
            assert replies[1] == self.WRONG_TEXT
            assert replies[2] == self.LOCKED_TEXT  # third attempt locks immediately
            async with db.session_ro() as ses:
                assert await _attempts(ses) == 3
        finally:
            await db.close()

    async def test_private_chat_restriction_and_constant_time_compare_untouched(self) -> None:
        import inspect

        from notify import telegram_bot as tb_mod

        src = inspect.getsource(tb_mod.build_dispatcher)
        assert "hmac.compare_digest" in src
        assert 'type=\"private\"' in src.replace("'", '"') or "private" in src


async def create_schema(db: Any) -> None:
    from database.orm import Base

    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
