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


# Fallback artifact used when an id is missing from the registry (defensive:
# effective_interval() must never raise for unknown ids).
_ZERO_ART = ArtifactConfig(item_id="_", name="_", category="illiquid")


class WeightedScheduler:
    """Weighted scan scheduler with adaptive hot/cold polling.

    Poll frequency is driven strictly by the artifact liquidity tier
    (weight: S=5 -> A=4 -> B=3 -> C=2 -> D=1), so Tier S/A items are scanned
    several times more often than Tier C/D ones::

        interval = base_interval * illiquid_mult / weight

    Registries without a tier table (legacy configs/tests) fall back to the
    explicit profit-threshold weighting:
    interval = base * illiquid_mult * (threshold/30)  (30% -> x1, 50% -> x1.67,
    200% -> x6.67); illiquid without threshold -> base * default_weight (x6.67).

    Adaptive overlay: items whose market snapshot is empty ("cold") are polled
    no faster than ``cold_poll_interval_sec``; as soon as lots appear (or a
    sale happened recently) the item becomes "hot" and is polled at
    ``hot_poll_interval_sec`` for near-real-time updates of live inventory.
    """

    def __init__(
        self,
        registry: ArtifactRegistry,
        base_interval: float = 60.0,
        illiquid_mult: float = 10.0,
        illiquid_default_weight: float = 6.67,
        hot_poll_interval_sec: float | None = None,
        cold_poll_interval_sec: float | None = None,
        activity_provider: Callable[[str], bool] | None = None,
    ) -> None:
        self.registry = registry
        self.base_interval = base_interval
        self.illiquid_mult = illiquid_mult
        self.illiquid_default_weight = illiquid_default_weight
        # Adaptive hot/cold tiers are opt-in: only enabled when explicitly
        # configured (e.g. from settings in AppContainer). When unset the
        # scheduler keeps its classic pure-weighted behaviour.
        self.hot_poll_interval_sec = (
            max(0.5, hot_poll_interval_sec) if hot_poll_interval_sec is not None else None
        )
        self.cold_poll_interval_sec: float | None = None
        if cold_poll_interval_sec is not None:
            floor = self.hot_poll_interval_sec or 2.0
            self.cold_poll_interval_sec = max(floor, cold_poll_interval_sec)
        #: item_id -> True when the item currently has active lots / recent sales
        self.activity_provider = activity_provider
        self._heap: list[_ScheduledItem] = []
        self._deferred: set[str] = set()
        self.rebuild()

    def interval_for(self, artifact: ArtifactConfig) -> float:
        """Poll cadence strictly driven by the liquidity tier weight.

        Tier weights S=5, A=4, B=3, C=2, D=1 (see ``ArtifactRegistry.weight_for``):

            interval = base_interval * illiquid_mult / weight

        so Tier S is polled ``illiquid_mult/5`` times more often than a flat
        base and Tier D ``illiquid_mult`` times less often — S/A are scanned
        several-fold more frequently than C/D. Registries without a tier
        table (legacy configs/tests) fall back to the explicit profit-
        threshold weighting below.
        """
        weight = self._weight_for(artifact)
        if weight is not None:
            return self.base_interval * self.illiquid_mult / max(1, int(weight))
        # legacy fallback: threshold-derived weighting (no tier table wired)
        if artifact.effective_category() == "liquid":
            return self.base_interval
        if artifact.profit_threshold_pct:
            weight_f = artifact.profit_threshold_pct / 30.0
        else:
            weight_f = self.illiquid_default_weight
        return self.base_interval * self.illiquid_mult * weight_f

    def _weight_for(self, artifact: ArtifactConfig) -> int | None:
        """Tier poll weight from the registry when it supports the tier API."""
        getter = getattr(self.registry, "weight_for", None)
        if getter is None:
            return None
        try:
            weight = int(getter(artifact.item_id))
        except Exception:
            return None
        return weight if weight >= 1 else None

    def _is_active(self, item_id: str) -> bool:
        if self.activity_provider is None:
            return False
        try:
            return bool(self.activity_provider(item_id))
        except Exception:
            return False

    def effective_interval(self, item_id: str) -> float:
        """Adaptive poll interval for one item (hot vs cold priority tiers).

        When the adaptive tiers are disabled (constructor args left as None)
        this simply returns the classic weighted ``interval_for`` value.
        """
        base = self.interval_for(self.registry.get(item_id) or _ZERO_ART)
        if self.hot_poll_interval_sec is None and self.cold_poll_interval_sec is None:
            return base
        hot = self.hot_poll_interval_sec if self.hot_poll_interval_sec is not None else 2.0
        cold = self.cold_poll_interval_sec if self.cold_poll_interval_sec is not None else base
        if self._is_active(item_id):
            # hot: most aggressive cadence allowed for this item's tier
            return min(base, hot)
        # cold: never faster than the configured floor, but keep heavy
        # illiquid items on their long weighted interval
        return max(min(base, cold), hot) if base <= cold else base

    def rebuild(self) -> None:
        self._heap = []
        now = time.monotonic()
        for idx, art in enumerate(self.registry.all()):
            weight = self._weight_for(art) or 1
            tier_offset = 0.0 if self.base_interval <= 0 else (max(0, 5 - weight) * 1.5 + (idx % 8) * 0.1)
            heapq.heappush(
                self._heap, _ScheduledItem(now + tier_offset, art.item_id)
            )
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
                skipped.append(
                    _ScheduledItem(now + self.effective_interval(item.item_id), item.item_id)
                )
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
        ready: list[str] = []
        for item_id in ids:
            if stop.is_set():
                break
            if not await acquire_budget():
                # not enough API budget -> push the item back, never violate the limit
                scheduler.defer(item_id, delay=2.0)
                log.info("scheduler_deferred", item_id=item_id)
                continue
            scheduler._deferred.discard(item_id)
            ready.append(item_id)
        if ready:
            async def _safe_scan(iid: str) -> None:
                try:
                    await scan_item(iid)
                except Exception as exc:
                    log.error("scan_item_failed", item_id=iid, error=str(exc))

            await asyncio.gather(*(_safe_scan(iid) for iid in ready))
        await asyncio.sleep(0.1)
