"""Shared event persistence + notifier channel fan-out helper."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import structlog

from models.events import NotificationEvent

log = structlog.get_logger(__name__)


async def publish_and_fanout(
    bus: Any,
    notifiers: Sequence[Any],
    event: NotificationEvent,
    *,
    item_name: str = "",
    dedup_key: str | None = None,
) -> None:
    """Persist ``event`` to ``bus`` and enqueue it to all ``notifiers``."""
    await bus.publish(event)
    if not notifiers:
        return
    key = (
        dedup_key
        or event.lot_signature
        or f"{event.event_type.value}:{event.item_id}:{event.title}"
    )
    resolved_name = item_name or event.item_id
    for notifier in notifiers:
        try:
            renderable = notifier.render_event(event, item_name=resolved_name)
            await notifier.enqueue(key, renderable, event.detected_at)
        except Exception:
            log.exception("fanout_channel_failed", channel=getattr(notifier, "channel", "?"))
