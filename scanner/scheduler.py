"""Weighted scan scheduler with rate-limit budget awareness."""

from __future__ import annotations

import asyncio
import heapq
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import structlog

from config.artifacts import ArtifactConfig, ArtifactRegistry

log = structlog.get_logger(__name__)


@dataclass(order=True)
class _ScheduledItem:
    due_at: float
    item_id: str = field(compare=False)


class WeightedScheduler:
    """Liquid items scan every `base_interval`; illiquid ones are slower:

    interval = base * illiquid_mult * (threshold/30)  (30% -> x1, 50% -> x1.67, 200% -> x6.67)
    illiquid without threshold -> base * illiquid_default_weight (x6.67).
    """

    def __init__(
        self,
        registry: ArtifactRegistry,
        base_interval: float = 60.0,
        illiquid_mult: float = 10.0,
        illiquid_default_weight: float = 6.67,
    ) -> None:
        self.registry = registry
        self.base_interval = base_interval
        self.illiquid_mult = illiquid_mult
        self.illiquid_default_weight = illiquid_default_weight
        self._heap: list[_ScheduledItem] = []
        self._deferred: set[str] = set()
        self.rebuild()

    def interval_for(self, artifact: ArtifactConfig) -> float:
        if artifact.category == "liquid":
            return self.base_interval
        if artifact.profit_threshold_pct:
            weight = artifact.profit_threshold_pct / 30.0
        else:
            weight = self.illiquid_default_weight
        return self.base_interval * self.illiquid_mult * weight

    def rebuild(self) -> None:
        self._heap = []
        now = time.monotonic()
        for art in self.registry.all():
            heapq.heappush(self._heap, _ScheduledItem(now + self.interval_for(art), art.item_id))
        self._deferred.clear()

    def defer(self, item_id: str, delay: float) -> None:
        self._deferred.add(item_id)
        heapq.heappush(self._heap, _ScheduledItem(time.monotonic() + delay, item_id))

    def due_ids(self, limit: int = 8) -> list[str]:
        now = time.monotonic()
        out: list[str] = []
        skipped: list[_ScheduledItem] = []
        while self._heap and len(out) < limit:
            item = heapq.heappop(self._heap)
            if item.due_at > now:
                skipped.append(item)
                break
            art = self.registry.get(item.item_id)
            if art is not None:
                out.append(item.item_id)
                skipped.append(_ScheduledItem(now + self.interval_for(art), item.item_id))
        for item in skipped:
            heapq.heappush(self._heap, item)
        return out

    def next_due_in(self) -> float:
        if not self._heap:
            return self.base_interval
        return max(0.0, self._heap[0].due_at - time.monotonic())

    @property
    def deferred_count(self) -> int:
        return len(self._deferred)


async def scheduler_loop(
    scheduler: WeightedScheduler,
    acquire_budget: Callable[[], Awaitable[bool]],
    scan_item: Callable[[str], Awaitable[None]],
    batch_size: int = 8,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Main scan loop: never violates the API budget — defers items when short."""
    stop = stop_event or asyncio.Event()
    while not stop.is_set():
        ids = scheduler.due_ids(limit=batch_size)
        if not ids:
            await asyncio.sleep(min(scheduler.next_due_in(), 5.0))
            continue
        for item_id in ids:
            if stop.is_set():
                break
            if not await acquire_budget():
                # not enough API budget -> push the item back, never violate the limit
                scheduler.defer(item_id, delay=5.0)
                log.info("scheduler_deferred", item_id=item_id)
                continue
            scheduler._deferred.discard(item_id)
            try:
                await scan_item(item_id)
            except Exception as exc:
                log.error("scan_item_failed", item_id=item_id, error=str(exc))
        await asyncio.sleep(0.1)
