"""Misc repositories, analytics engine, deals engine, misc utils."""

from __future__ import annotations

import pytest

from database.repositories.misc import (
    ConfigRepository,
    DLQRepository,
    FeatureFlagsRepository,
    MarketRepository,
    MetaStateRepository,
    NotificationsRepository,
    SentLotsRepository,
)
from database.repositories.users import UsersRepository, hash_password, verify_password


class TestUsers:
    def test_hash_verify(self):
        h = hash_password("secret")
        assert verify_password("secret", h)
        assert not verify_password("wrong", h)
        assert not verify_password("x", "garbage")

    async def test_repo(self, session):
        repo = UsersRepository(session)
        await repo.create("alice", "pw123456", is_admin=True)
        assert await repo.verify("alice", "pw123456") is not None
        assert await repo.verify("alice", "bad") is None
        assert await repo.count() == 1
        await repo.create("bob", "pw123456")
        assert len(await repo.list_all()) == 2
        assert await repo.delete("bob")
        assert not await repo.delete("bob")


class TestSentLots:
    async def test_mark_and_check(self, session):
        repo = SentLotsRepository(session, cooldown_min=30)
        assert not await repo.is_sent("sig1")
        await repo.mark_sent("sig1", "y5vw", 100.0)
        assert await repo.is_sent("sig1")

    async def test_remark_extends(self, session):
        repo = SentLotsRepository(session)
        await repo.mark_sent("sig1", "y5vw", 100.0)
        await repo.mark_sent("sig1", "y5vw", 150.0)  # refresh
        assert await repo.is_sent("sig1")

    async def test_cleanup(self, session):
        repo = SentLotsRepository(session)
        await repo.mark_sent("sig1", "y5vw", 100.0)
        assert await repo.cleanup(older_than_hours=0) == 1
        assert not await repo.is_sent("sig1")


class TestDLQ:
    async def test_add_due_done(self, session):
        repo = DLQRepository(session)
        row = await repo.add("discord", {"a": 1})
        due = await repo.due()
        assert len(due) == 1
        await repo.mark_done(row.id)
        assert await repo.due() == []
        assert await repo.count_pending() == 0

    async def test_retry_backoff(self, session):
        repo = DLQRepository(session)
        row = await repo.add("discord", {"a": 1})
        await repo.mark_retry(row.id, backoff_sec=3600)
        assert await repo.due() == []  # not due yet
        assert await repo.count_pending() == 1


class TestConfigFlagsMeta:
    async def test_config_kv(self, session):
        repo = ConfigRepository(session)
        assert await repo.get("k") is None
        await repo.set("k", "v")
        assert await repo.get("k") == "v"
        await repo.set("k", "v2")
        assert (await repo.all())["k"] == "v2"

    async def test_flags(self, session):
        repo = FeatureFlagsRepository(session)
        assert not await repo.is_enabled("x")
        await repo.set("x", True)
        assert await repo.is_enabled("x")
        assert (await repo.all())["x"] is True

    async def test_meta_state(self, session):
        repo = MetaStateRepository(session)
        await repo.set("invalid:a:4:0", "1000")
        assert await repo.get("invalid:a:4:0") == "1000"
        assert "invalid:a:4:0" in await repo.invalidated_keys()
        await repo.delete("invalid:a:4:0")
        assert await repo.get("invalid:a:4:0") is None


class TestMarket:
    async def test_replace_and_get(self, session):
        repo = MarketRepository(session)
        await repo.replace_for_item(
            "y5vw",
            [
                {"quality": 4, "upgrade": 0, "min_price": 800.0, "lots_count": 3},
                {"quality": 4, "upgrade": 15, "min_price": 5000.0, "lots_count": 1},
            ],
        )
        assert await repo.get_price("y5vw", 4, 0) == 800.0
        assert len(await repo.all_for_item("y5vw")) == 2
        await repo.replace_for_item(
            "y5vw", [{"quality": 4, "upgrade": 0, "min_price": 700.0, "lots_count": 5}]
        )
        assert await repo.get_price("y5vw", 4, 0) == 700.0
        assert len(await repo.all_for_item("y5vw")) == 1


class TestNotificationsRepo:
    async def test_add_and_recent(self, session):
        repo = NotificationsRepository(session)
        await repo.add("dump", "y5vw", {"drop_pct": 25})
        await repo.add("lot", "rn1z", {"price": 100})
        rows = await repo.recent(limit=10)
        assert len(rows) == 2
        dumps = await repo.recent(event_type="dump")
        assert len(dumps) == 1
        assert await repo.count_since("dump", "y5vw", minutes=60) == 1


class TestAnalyticsEngine:
    async def test_digest_trends_forecast(self, session_factory):
        from analytics.analytics import AnalyticsEngine
        from database.repositories.history import HistoryRepository

        async with session_factory() as s:
            repo = HistoryRepository(s)
            for p in (100, 110, 120, 130, 140):
                await repo.add_sale("a", 4, 0, float(p))
            await s.commit()

        engine = AnalyticsEngine(session_factory)
        digest = await engine.daily_digest()
        assert digest["items"][0]["item_id"] == "a"

        trends = await engine.trends("a", days=7)
        assert trends["avg_now"] == pytest.approx(120.0)

        forecast = await engine.forecast_price([100, 110, 120, 130, 140])
        assert len(forecast) == 3
        assert forecast[0] > 140  # linear uptrend
        assert await engine.forecast_price([1.0, 2.0]) == []


class TestDealsEngine:
    async def test_close_retry_and_summary(self, session_factory):
        from deals.engine import DealsEngine

        class FakeDB:
            def __init__(self, sf):
                self.session_factory = sf

            def session(self):
                factory = self.session_factory

                class _CM:
                    async def __aenter__(self):
                        self.s = factory()
                        return self.s

                    async def __aexit__(self, *exc):
                        if exc[0] is None:
                            await self.s.commit()
                        else:
                            await self.s.rollback()
                        await self.s.close()
                        return False

                return _CM()

        db = FakeDB(session_factory)
        engine = DealsEngine(db, fee=0.05)
        async with db.session() as s:
            from database.repositories.deals import DealsRepository

            row = await DealsRepository(s).create("alice", "y5vw", 4, 0, 1, 800.0)
            deal_id = row.id

        closed = await engine.close_deal(deal_id, "alice", version=1, sell_price=1000.0)
        assert closed.status == "closed"

        from database.repositories.deals import DealConflictError

        with pytest.raises(DealConflictError):
            await engine.close_deal(deal_id, "alice", version=1, sell_price=1000.0)

        summary = await engine.summary("alice")
        assert summary.realized_profit == pytest.approx(150.0)
