"""Misc repositories and analytics engine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from database.orm import DLQRow, NotificationRow, SentLotRow
from database.repositories.misc import (
    DLQRepository,
    MarketRepository,
    MetaStateRepository,
    NotificationsRepository,
    SentLotsRepository,
)


class TestSentLots:
    async def test_claim_queue_and_release_unconfirmed(self, session):
        repo = SentLotsRepository(session, cooldown_min=30)
        assert await repo.try_claim("sig1", "y5vw", 100.0) is True
        assert await repo.try_claim("sig1", "y5vw", 100.0) is False
        assert "sig1" in await repo.sent_set(["sig1"])

        # Simulate stale unconfirmed claim (>60s old with queued_at=NULL)
        old = datetime.now(UTC) - timedelta(seconds=120)
        await session.execute(
            update(SentLotRow).where(SentLotRow.signature == "sig1").values(created_at=old)
        )
        assert await repo.release_unconfirmed(older_than_sec=60) == 1
        assert await repo.try_claim("sig1", "y5vw", 100.0) is True

        # Published claim (published_at set) is NOT released even when queued_at is NULL
        await repo.mark_published("sig1")
        await session.execute(
            update(SentLotRow).where(SentLotRow.signature == "sig1").values(created_at=old)
        )
        assert await repo.release_unconfirmed(older_than_sec=60) == 0

        # Confirmed claim (queued_at set) is NOT released
        await repo.mark_queued("sig1")
        await session.execute(
            update(SentLotRow).where(SentLotRow.signature == "sig1").values(created_at=old)
        )
        assert await repo.release_unconfirmed(older_than_sec=60) == 0

    async def test_cleanup(self, session):
        repo = SentLotsRepository(session)
        await repo.try_claim("sig1", "y5vw", 100.0)
        assert await repo.cleanup(older_than_hours=0) == 1
        assert await repo.sent_set(["sig1"]) == set()


class TestDLQ:
    async def test_add_due_lease_done_dead(self, session):
        repo = DLQRepository(session)
        row = await repo.add("discord", {"a": 1})
        await repo.add("telegram", {"b": 2})

        # Channel filter prevents disabled channel starvation
        due = await repo.due(limit=10, channels=["discord"], lease_sec=300)
        assert [r.id for r in due] == [row.id]
        # Leased row is not returned again while lease is active
        assert await repo.due(limit=10, channels=["discord"], lease_sec=300) == []

        # B1: narrowed payload & masked error saved on retry
        await repo.mark_retry(
            row.id,
            backoff_sec=0,
            payload={"chat_ids": [42]},
            last_error="socks5://user:SecretPass123@127.0.0.1:1081 failed",
        )
        due2 = await repo.due(limit=10, channels=["discord"], lease_sec=300)
        assert due2[0].dead_at is None
        assert len(due2) == 1
        assert '"chat_ids":' in due2[0].payload
        assert "SecretPass123" not in due2[0].last_error

        await repo.mark_done(row.id)
        assert await repo.due(limit=10, channels=["discord"]) == []

    async def test_dead_retention(self, session):
        repo = DLQRepository(session)
        row = await repo.add("discord", {"x": 1})
        await repo.mark_dead(row.id, last_error="poison")
        assert (await session.scalar(select(DLQRow.dead_at).where(DLQRow.id == row.id))) is not None
        assert await repo.count_pending() == 0
        assert await repo.count_dead() == 1
        assert await repo.cleanup_done(older_than_hours=0) == 0
        assert await repo.cleanup_dead(older_than_days=14) == 0

        old = datetime.now(UTC) - timedelta(days=15)
        await session.execute(
            update(DLQRow).where(DLQRow.id == row.id).values(created_at=old, dead_at=old)
        )
        assert await repo.cleanup_dead(older_than_days=14) == 1


class TestMetaState:
    async def test_meta_state(self, session):
        repo = MetaStateRepository(session)
        await repo.set("invalid:a:4:0", "1000")
        assert await repo.get("invalid:a:4:0") == "1000"
        assert "invalid:a:4:0" in await repo.invalidated_keys()
        await repo.delete("invalid:a:4:0")
        assert await repo.get("invalid:a:4:0") is None


class TestMarket:
    async def test_replace_upsert_and_get(self, session):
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
        await repo.replace_for_item("y5vw", [])
        assert await repo.all_for_item("y5vw") == []


class TestNotificationsRepo:
    async def test_add_recent_and_cleanup(self, session):
        repo = NotificationsRepository(session)
        r1 = await repo.add("dump", "y5vw", {"drop_pct": 25})
        await repo.add("lot", "rn1z", {"price": 100})
        rows = await repo.recent(limit=10)
        assert len(rows) == 2
        assert await repo.count_since("dump", "y5vw", minutes=60) == 1

        old = datetime.now(UTC) - timedelta(days=35)
        await session.execute(
            update(NotificationRow).where(NotificationRow.id == r1.id).values(created_at=old)
        )
        assert await repo.cleanup(older_than_days=30) == 1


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
        assert forecast[0] > 140
        assert await engine.forecast_price([1.0, 2.0]) == []
