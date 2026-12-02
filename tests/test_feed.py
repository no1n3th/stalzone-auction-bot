"""Notification bus: persistence + fan-out to in-process subscribers."""

from __future__ import annotations

from models.events import EventType, NotificationEvent
from notify.feed import NotificationBus


class FakeDB:
    def __init__(self, session_factory):
        self.session_factory = session_factory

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


class TestNotificationBus:
    async def test_publish_persists(self, session_factory):
        bus = NotificationBus(FakeDB(session_factory))
        event = NotificationEvent(event_type=EventType.DUMP, item_id="y5VW", title="t")
        await bus.publish(event)  # must not raise

    async def test_subscriber_called(self, session_factory):
        bus = NotificationBus(FakeDB(session_factory))
        got = []

        async def sub(e):
            got.append(e)

        bus.subscribe(sub)
        await bus.publish(NotificationEvent(event_type=EventType.LOT, item_id="a", title="t"))
        assert len(got) == 1

    async def test_subscriber_failure_isolated(self, session_factory):
        bus = NotificationBus(FakeDB(session_factory))

        async def bad(e):
            raise RuntimeError("sub crash")

        async def good(e):
            got.append(e)

        got = []
        bus.subscribe(bad)
        bus.subscribe(good)
        await bus.publish(NotificationEvent(event_type=EventType.LOT, item_id="a", title="t"))
        assert len(got) == 1

    async def test_persist_failure_isolated(self):
        class BrokenDB:
            def session(self):
                raise RuntimeError("db down")

        bus = NotificationBus(BrokenDB())
        got = []

        async def sub(e):
            got.append(e)

        bus.subscribe(sub)
        await bus.publish(NotificationEvent(event_type=EventType.LOT, item_id="a", title="t"))
        assert len(got) == 1  # subscribers still notified despite DB failure
