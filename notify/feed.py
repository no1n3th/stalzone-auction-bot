"""In-process pub/sub: persists notifications and fans out to subscribers."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

import structlog

from database.engine import Database
from database.repositories.misc import NotificationsRepository
from models.events import NotificationEvent
from utils.dbsession import write_session

log = structlog.get_logger(__name__)


Subscriber = Callable[[NotificationEvent], Coroutine[Any, Any, None]]


class NotificationBus:
    """Fan-out for notification events: DB persist + in-process subscribers."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._subscribers: list[Subscriber] = []

    def subscribe(self, fn: Subscriber) -> None:
        self._subscribers.append(fn)

    async def publish(self, event: NotificationEvent) -> None:
        """Persist -> subscribers. Never raises."""
        try:
            async with write_session(self.db) as session:
                await NotificationsRepository(session).add(
                    event.event_type.value, event.item_id, event.as_dict()
                )
        except Exception as exc:
            log.error("notify_persist_failed", error=str(exc))

        for fn in self._subscribers:
            try:
                await fn(event)
            except Exception as exc:
                log.error("notify_subscriber_failed", error=str(exc))
