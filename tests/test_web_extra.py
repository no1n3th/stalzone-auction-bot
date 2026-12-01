"""Extra coverage: feed routes, admin replay, market series, metrics, sessions."""

from __future__ import annotations

from datetime import UTC

import pytest
from starlette.testclient import TestClient

from tests.test_web import FakeDB, _register_and_login, app_container, client  # noqa: F401
from web.app import create_app


class TestFeedAPI:
    async def test_notifications_list(self, client, app_container):  # noqa: F811
        await _register_and_login(client)
        from models.events import EventType, NotificationEvent

        await app_container.bus.publish(
            NotificationEvent(event_type=EventType.DUMP, item_id="y5vw", title="Дамп")
        )
        r = await client.get("/api/notifications")
        assert r.status_code == 200
        assert r.json()[0]["event_type"] == "dump"
        r = await client.get("/api/notifications", params={"event_type": "dump"})
        assert len(r.json()) == 1
        r = await client.get("/api/notifications", params={"event_type": "lot"})
        assert r.json() == []

    def test_ws_feed_auth_fail(self, app_container):  # noqa: F811
        app = create_app(app_container)
        with TestClient(app) as c, c.websocket_connect("/api/ws/feed") as ws:
            ws.send_text("x")
            with pytest.raises(Exception):
                ws.receive_json()

    def test_ws_feed_receives_events(self, app_container, session_factory):  # noqa: F811
        app = create_app(app_container)
        with TestClient(app) as c:
            c.post("/api/auth/register", json={"username": "admin", "password": "secret123"})
            c.post("/api/auth/login", json={"username": "admin", "password": "secret123"})
            with c.websocket_connect("/api/ws/feed") as ws:
                from models.events import EventType, NotificationEvent

                c.portal.call(
                    app_container.bus.publish,
                    NotificationEvent(event_type=EventType.LOT, item_id="y5vw", title="Лот"),
                )
                payload = ws.receive_json()
                assert payload["event_type"] == "lot"


class TestAdminReplay:
    async def test_replay_dlq_no_notifier(self, client):  # noqa: F811
        await _register_and_login(client)
        r = await client.post("/api/admin/replay-dlq")
        assert r.status_code == 400

    async def test_replay_dlq_with_notifier(self, client, app_container):  # noqa: F811
        await _register_and_login(client)

        class FakeNotifier:
            async def replay_dlq(self, payloads):
                return len(payloads), 0

        app_container.notifier = FakeNotifier()
        from database.repositories.misc import DLQRepository

        async with app_container.db.session() as s:
            await DLQRepository(s).add("discord", {"embed": {}})
        r = await client.post("/api/admin/replay-dlq")
        assert r.status_code == 200
        assert r.json()["sent"] == 1

    async def test_users_admin_flow(self, client):  # noqa: F811
        await _register_and_login(client)
        await client.post("/api/auth/register", json={"username": "user2", "password": "secret123"})
        r = await client.get("/api/auth/users")
        assert r.status_code == 200 and len(r.json()) == 2
        r = await client.delete("/api/auth/users/user2")
        assert r.status_code == 204
        r = await client.delete("/api/auth/users/user2")
        assert r.status_code == 404

    async def test_logout(self, client):  # noqa: F811
        await _register_and_login(client)
        r = await client.post("/api/auth/logout")
        assert r.status_code == 204


class TestMarketSeries:
    async def test_daily_prices_forecast_digest(self, client, session_factory):  # noqa: F811
        await _register_and_login(client)
        from datetime import datetime, timedelta

        from database.repositories.history import HistoryRepository

        async with session_factory() as s:
            repo = HistoryRepository(s)
            base = datetime.now(UTC) - timedelta(days=5)
            for i, p in enumerate((100, 110, 120, 130, 140)):
                await repo.add_sale("y5vw", 4, 0, float(p), created_at=base + timedelta(days=i))
            await repo.add_sale("y5vw", 4, 0, 150.0)  # today, for the 24h digest
            await s.commit()

        r = await client.get("/api/daily-prices/y5vw", params={"quality": 4, "upgrade": 0})
        assert r.status_code == 200
        assert len(r.json()) == 6

        r = await client.get("/api/forecast/y5vw", params={"quality": 4, "upgrade": 0})
        assert r.status_code == 200
        assert len(r.json()["forecast"]) == 3

        r = await client.get("/api/digest")
        assert r.status_code == 200
        assert r.json()["items"][0]["item_id"] == "y5vw"

    async def test_deals_filters(self, client):  # noqa: F811
        await _register_and_login(client)
        await client.post("/api/deals", json={"item_id": "y5vw", "buy_price": 100})
        await client.post("/api/deals", json={"item_id": "rn1z", "buy_price": 200})
        r = await client.get("/api/deals", params={"item_id": "y5vw"})
        assert len(r.json()) == 1
        r = await client.get("/api/deals", params={"status": "closed"})
        assert r.json() == []
        r = await client.patch("/api/deals/999", json={"version": 1, "buy_price": 1})
        assert r.status_code in (404, 409)
        r = await client.post("/api/deals/999/close", json={"version": 1, "sell_price": 1})
        assert r.status_code in (404, 409)


class TestMetricsEnabled:
    def test_enabled_collector(self):
        from metrics.metrics import MetricsCollector

        m = MetricsCollector(enabled=True)
        m.inc("lots_fetched", 2)
        m.set_gauge("memory_headroom_mb", 100)
        assert m.get("lots_fetched") == 2
        assert b"stalzone_lots_fetched" in m.render()

    def test_disabled_render(self):
        from metrics.metrics import MetricsCollector

        m = MetricsCollector(enabled=False)
        assert m.render() == b"# metrics disabled\n"


class TestSessions:
    def test_session_lifecycle(self):
        from utils import sessions

        token = sessions.create("alice")
        assert sessions.get(token) == "alice"
        sessions.drop(token)
        assert sessions.get(token) is None
        assert sessions.get(None) is None
        assert sessions.get("garbage") is None
