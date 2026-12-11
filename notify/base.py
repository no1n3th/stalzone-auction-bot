"""Common notifier abstraction shared by all notification channels."""

from __future__ import annotations

import abc
import asyncio
from datetime import datetime
from typing import Any


class BaseNotifier(abc.ABC):
    """A notification transport with an internal send queue.

    Implementations must be resilient: ``enqueue`` never raises on a full
    queue (drop + warn), and ``run_sender`` drains the queue on shutdown and
    routes permanently failed payloads to the DLQ repository.
    """

    #: short channel identifier used in DLQ rows ("discord", "telegram", ...)
    channel: str = "unknown"
    item_names: dict[str, str]

    @abc.abstractmethod
    async def enqueue(
        self,
        key: str,
        renderable: Any,
        detected_at: datetime,
        chart_png: bytes | None = None,
        *,
        skip_dlq: bool = False,
    ) -> None:
        """Queue one rendered payload for asynchronous delivery."""

    @abc.abstractmethod
    async def run_sender(self, stop: asyncio.Event) -> None:
        """Background sender loop until ``stop`` is set and the queue drains."""

    def render_event(self, event: Any, item_name: str = "") -> Any:
        """Channel-specific rendering of a NotificationEvent for ``enqueue``.

        Discord returns an embed dict, Telegram returns HTML text; plain
        strings are passed through unchanged by the senders.
        """
        return event

    @abc.abstractmethod
    async def replay_dlq(self, payloads: list[dict[str, Any]]) -> tuple[int, int]:
        """Re-send stored DLQ payloads; returns (sent, failed)."""

    @property
    def queue_size(self) -> int:
        """Current pending payload count (for monitoring / /status)."""
        return self.queue.qsize()

    #: backing queue, set by concrete implementations
    queue: asyncio.Queue[Any]
