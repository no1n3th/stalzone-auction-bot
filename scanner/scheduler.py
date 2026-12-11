"""Weighted scan scheduler with rate-limit budget awareness."""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from config.artifacts import ArtifactConfig, ArtifactRegistry

log = structlog.get_logger(__name__)


@dataclass(order=True)
class _ScheduledItem:
    due_at: float
    item_id: str = field(compare=False)
    gen: int = field(compare=False, default=0)


_ZERO_ART = ArtifactConfig(item_id="_", name="_", category="illiquid")


class WeightedScheduler:
    """Weighted scan scheduler with adaptive hot/cold polling."""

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
        self.hot_poll_interval_sec = (
            max(0.5, hot_poll_interval_sec) if hot_poll_interval_sec is not None else None
        )
        self.cold_poll_interval_sec: float | None = None
        if cold_poll_interval_sec is not None:
            floor = self.hot_poll_interval_sec or 2.0
            self.cold_poll_interval_sec = max(floor, cold_poll_interval_sec)
        self.activity_provider = activity_provider
        self._heap: list[_ScheduledItem] = []
        self._gen: dict[str, int] = {}
        self._deferred: set[str] = set()
        self.rebuild()

    def _push(self, item_id: str, due_at: float) -> None:
        g = self._gen.get(item_id, 0) + 1
        self._gen[item_id] = g
        heapq.heappush(self._heap, _ScheduledItem(due_at, item_id, g))

    def interval_for(self, artifact: ArtifactConfig) -> float:
        weight = self._weight_for(artifact)
        if weight is not None:
            return self.base_interval * self.illiquid_mult / max(1, int(weight))
        if artifact.effective_category() == "liquid":
            return self.base_interval
        weight_f = (
            artifact.profit_threshold_pct / 30.0
            if artifact.profit_threshold_pct
            else self.illiquid_default_weight
        )
        return self.base_interval * self.illiquid_mult * weight_f

    def _weight_for(self, artifact: ArtifactConfig) -> int | None:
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
        base = self.interval_for(self.registry.get(item_id) or _ZERO_ART)
        if self.hot_poll_interval_sec is None and self.cold_poll_interval_sec is None:
            return base
        hot = self.hot_poll_interval_sec if self.hot_poll_interval_sec is not None else 2.0
        cold = self.cold_poll_interval_sec if self.cold_poll_interval_sec is not None else base
        if self._is_active(item_id):
            return min(base, hot)
        return max(min(base, cold), hot) if base <= cold else base

    def rebuild(self) -> None:
        self._heap = []
        self._gen.clear()
        now = time.monotonic()
        for idx, art in enumerate(self.registry.all()):
            weight = self._weight_for(art) or 1
            raw_offset = max(0, 5 - weight) * 1.5 + (idx % 8) * 0.1
            tier_offset = (
                0.0
                if self.base_interval <= 0
                else min(raw_offset, max(0.0, self.interval_for(art) * 0.5))
            )
            self._push(art.item_id, now + tier_offset)
        self._deferred.clear()

    def add(self, artifact: ArtifactConfig) -> None:
        if artifact.item_id not in self._gen:
            self._push(artifact.item_id, time.monotonic())

    def complete(self, item_id: str) -> None:
        if self.registry.get(item_id) is None:
            self._gen.pop(item_id, None)
            self._deferred.discard(item_id)
            return
        self._push(item_id, time.monotonic() + self.effective_interval(item_id))

    def defer(self, item_id: str, delay: float) -> None:
        self._deferred.add(item_id)
        self._push(item_id, time.monotonic() + delay)

    def clear_deferred(self, item_id: str) -> None:
        self._deferred.discard(item_id)

    def due_ids(self, limit: int = 8) -> list[str]:
        now = time.monotonic()
        out: list[str] = []
        while self._heap and len(out) < limit:
            top = self._heap[0]
            if top.gen != self._gen.get(top.item_id):
                heapq.heappop(self._heap)
                continue
            if top.due_at > now:
                break
            heapq.heappop(self._heap)
            art = self.registry.get(top.item_id)
            if art is None:
                self._gen.pop(top.item_id, None)
                continue
            out.append(top.item_id)
            self._push(top.item_id, now + max(3600.0, self.effective_interval(top.item_id)))
        return out

    def next_due_in(self) -> float:
        while self._heap and self._heap[0].gen != self._gen.get(self._heap[0].item_id):
            heapq.heappop(self._heap)
        if not self._heap:
            return self.base_interval
        return max(0.0, self._heap[0].due_at - time.monotonic())

    @property
    def deferred_count(self) -> int:
        return len(self._deferred)


async def _wait_stop(delay: float, stop: asyncio.Event) -> None:
    if delay <= 0:
        return
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=delay)


async def _wait_slot_or_stop(
    slot_freed: asyncio.Event, stop: asyncio.Event, timeout: float
) -> None:
    if timeout <= 0 or stop.is_set():
        return
    slot_freed.clear()
    wait_slot = asyncio.create_task(slot_freed.wait(), name="sched_wait_slot")
    wait_stop = asyncio.create_task(stop.wait(), name="sched_wait_stop")
    try:
        _done, pending = await asyncio.wait(
            {wait_slot, wait_stop},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
    finally:
        for task in (wait_slot, wait_stop):
            if not task.done():
                task.cancel()


LAST_SUCCESSFUL_SCAN_TS: float = 0.0
_HEARTBEAT_PATH = Path(__file__).resolve().parent.parent / "data" / ".heartbeat"


def _touch_heartbeat() -> None:
    global LAST_SUCCESSFUL_SCAN_TS
    LAST_SUCCESSFUL_SCAN_TS = time.time()
    with contextlib.suppress(OSError):
        if _HEARTBEAT_PATH.parent.exists():
            _HEARTBEAT_PATH.touch(exist_ok=True)


async def scheduler_loop(
    scheduler: WeightedScheduler,
    acquire_budget: Callable[[], Awaitable[bool]],
    scan_item: Callable[[str], Awaitable[bool | None]],
    batch_size: int = 8,
    stop_event: asyncio.Event | None = None,
    scan_timeout: float = 45.0,
    shutdown_timeout: float = 10.0,
) -> None:
    """Main scan loop: bounded semaphore pool with immediate slot release."""
    stop = stop_event or asyncio.Event()
    max_workers = max(1, int(batch_size))
    sem = asyncio.Semaphore(max_workers)
    in_flight = 0
    slot_freed = asyncio.Event()
    active_tasks: set[asyncio.Task[None]] = set()
    deferred_since_log = 0
    last_deferred_log = 0.0

    def _flush_deferred_log(force: bool = False) -> None:
        nonlocal deferred_since_log, last_deferred_log
        if deferred_since_log <= 0:
            return
        now = time.monotonic()
        if force or (now - last_deferred_log) >= 10.0:
            log.info("scheduler_deferred", count=deferred_since_log)
            deferred_since_log = 0
            last_deferred_log = now

    async def _run_worker(iid: str) -> None:
        nonlocal in_flight
        try:
            res = await asyncio.wait_for(scan_item(iid), timeout=scan_timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("scan_item_failed", item_id=iid, error=str(exc))
        else:
            if res is not False:
                _touch_heartbeat()
        finally:
            scheduler.complete(iid)
            in_flight = max(0, in_flight - 1)
            sem.release()
            slot_freed.set()

    try:
        while not stop.is_set():
            free_slots = max_workers - in_flight
            if free_slots <= 0:
                await _wait_slot_or_stop(slot_freed, stop, min(scheduler.next_due_in(), 1.0))
                continue

            ids = scheduler.due_ids(limit=free_slots)
            if not ids:
                _flush_deferred_log()
                await _wait_slot_or_stop(slot_freed, stop, min(scheduler.next_due_in(), 1.0))
                continue

            spawned = 0
            for item_id in ids:
                if stop.is_set():
                    scheduler.defer(item_id, delay=0.5)
                    break
                if not await acquire_budget():
                    scheduler.defer(item_id, delay=2.0)
                    deferred_since_log += 1
                    continue
                scheduler.clear_deferred(item_id)
                await sem.acquire()
                if stop.is_set():
                    sem.release()
                    scheduler.defer(item_id, delay=0.5)
                    break
                in_flight += 1
                spawned += 1
                task = asyncio.create_task(_run_worker(item_id), name=f"scan:{item_id}")
                active_tasks.add(task)
                task.add_done_callback(active_tasks.discard)

            _flush_deferred_log()
            if spawned == 0:
                await _wait_slot_or_stop(slot_freed, stop, min(scheduler.next_due_in(), 1.0))
    finally:
        _flush_deferred_log(force=True)
        if active_tasks:
            _done, pending = await asyncio.wait(active_tasks, timeout=max(0.1, shutdown_timeout))
            for task in pending:
                task.cancel()
            for task in active_tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
