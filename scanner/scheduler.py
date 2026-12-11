"""Weighted scan scheduler with point-based budget pacing."""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from config.artifacts import ArtifactConfig, ArtifactRegistry, item_points

log = structlog.get_logger(__name__)


@dataclass(order=True)
class _ScheduledItem:
    due_at: float
    item_id: str = field(compare=False)
    gen: int = field(compare=False, default=0)


_ZERO_ART = ArtifactConfig(item_id="_", name="_", category="illiquid")


class WeightedScheduler:
    """Point-based budget-aware scan scheduler."""

    def __init__(
        self,
        registry: ArtifactRegistry,
        base_interval: float = 60.0,
        illiquid_mult: float = 10.0,
        illiquid_default_weight: float = 6.67,
        hot_poll_interval_sec: float | None = None,
        cold_poll_interval_sec: float | None = None,
        activity_provider: Callable[[str], bool] | None = None,
        settings: Any = None,
        seasons: Any = None,
    ) -> None:
        self.registry = registry
        self.base_interval = base_interval
        self.illiquid_mult = illiquid_mult
        self.illiquid_default_weight = illiquid_default_weight
        self.hot_poll_interval_sec = (
            max(0.5, hot_poll_interval_sec) if hot_poll_interval_sec is not None else None
        )
        self.settings = settings
        self.seasons = seasons
        self._heap: list[_ScheduledItem] = []
        self._gen: dict[str, int] = {}
        self._deferred: set[str] = set()
        self.rebuild()

    def _push(self, item_id: str, due_at: float) -> None:
        g = self._gen.get(item_id, 0) + 1
        self._gen[item_id] = g
        heapq.heappush(self._heap, _ScheduledItem(due_at, item_id, g))

    def _allowed_tiers(self) -> set[str] | None:
        if self.settings is None:
            return None
        tiers = getattr(self.settings, "allowed_tier_set", None)
        return set(tiers) if tiers else None

    def _is_allowed(self, artifact: ArtifactConfig) -> bool:
        allowed = self._allowed_tiers()
        if not allowed:
            return True
        return str(artifact.tier or "D").upper() in allowed

    def _active_artifacts(self) -> list[ArtifactConfig]:
        return [art for art in self.registry.all() if self._is_allowed(art)]

    def _season_bonus_for(self, item_id: str) -> float:
        if self.seasons is None:
            return 0.0
        try:
            if hasattr(self.seasons, "points_bonus"):
                act = (
                    float(getattr(self.settings, "season_active_bonus_points", 6))
                    if self.settings
                    else 6.0
                )
                grw = (
                    float(getattr(self.settings, "season_growth_bonus_points", 2))
                    if self.settings
                    else 2.0
                )
                dec = (
                    float(getattr(self.settings, "season_decline_bonus_points", -1))
                    if self.settings
                    else -1.0
                )
                return float(
                    self.seasons.points_bonus(
                        item_id, active_bonus=act, growth_bonus=grw, decline_bonus=dec
                    )
                )
            if not self.seasons.is_seasonal(item_id):
                return 0.0
            return (
                float(getattr(self.settings, "season_active_bonus_points", 6))
                if self.settings
                else 6.0
            )
        except Exception:
            return 0.0

    def score_for(self, artifact: ArtifactConfig) -> int:
        eff_q = artifact.effective_min_quality
        best_q = 3 if eff_q <= 3 else eff_q
        rw = (
            getattr(self.settings, "points_rarity_weights", None)
            if self.settings is not None
            else None
        )
        return item_points(
            artifact.tier,
            quality=best_q,
            upgrade=0,
            season_bonus=self._season_bonus_for(artifact.item_id),
            rarity_weights=rw,
        )

    def budget_rps(self, active_count: int | None = None) -> float:
        if self.settings is None:
            return 0.0
        cap = float(getattr(self.settings, "rate_limit_capacity", 400))
        win = max(1.0, float(getattr(self.settings, "rate_limit_window_sec", 60)))
        n_items = len(self._active_artifacts()) if active_count is None else max(0, active_count)
        hist_rows = max(200, int(getattr(self.settings, "history_rows_per_item", 500)))
        hist_interval = max(1.0, float(getattr(self.settings, "history_sync_interval_sec", 900)))
        history_rps = n_items * math.ceil(hist_rows / 200) / hist_interval
        fast_track_rps = 0.0
        if getattr(self.settings, "fresh_48h_enabled", False):
            fast_track_rps = max(0.0, float(getattr(self.settings, "fresh_48h_budget_rps", 0.0)))
        return cap / win * 0.85 - history_rps - fast_track_rps

    def _legacy_interval_for(self, artifact: ArtifactConfig) -> float:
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

    def interval_for(self, artifact: ArtifactConfig) -> float:
        if self.base_interval <= 0:
            return 0.0
        if self.settings is not None:
            active = self._active_artifacts()
            b_rps = self.budget_rps(active_count=len(active))
            if b_rps > 0.0 and active:
                total_score = sum(self.score_for(a) for a in active)
                score_i = max(1, self.score_for(artifact))
                hot_floor = (
                    self.hot_poll_interval_sec
                    if self.hot_poll_interval_sec is not None
                    else float(getattr(self.settings, "hot_poll_interval_sec", 5.0))
                )
                return max(hot_floor, total_score / (b_rps * score_i))
        return self._legacy_interval_for(artifact)

    def _weight_for(self, artifact: ArtifactConfig) -> int | None:
        getter = getattr(self.registry, "weight_for", None)
        if getter is None:
            return None
        try:
            weight = int(getter(artifact.item_id))
        except Exception:
            return None
        return weight if weight >= 1 else None

    def effective_interval(self, item_id: str) -> float:
        art = self.registry.get(item_id) or _ZERO_ART
        base = self.interval_for(art)
        if self.settings is None and self.hot_poll_interval_sec is not None:
            return max(self.hot_poll_interval_sec, base) if base > 0 else 0.0
        return base

    def rebuild(self) -> None:
        self._heap = []
        self._gen.clear()
        now = time.monotonic()
        active = self._active_artifacts()
        n = max(1, len(active))
        for idx, art in enumerate(active):
            iv = self.interval_for(art)
            offset = (
                0.0
                if (self.base_interval <= 0 or iv <= 0)
                else min(((idx + 0.5) / n) * iv * 0.5, iv * 0.5)
            )
            self._push(art.item_id, now + offset)
        self._deferred.clear()

    def add(self, artifact: ArtifactConfig) -> None:
        if self._is_allowed(artifact) and artifact.item_id not in self._gen:
            self._push(artifact.item_id, time.monotonic())

    def complete(self, item_id: str) -> None:
        art = self.registry.get(item_id)
        if art is None or not self._is_allowed(art):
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
            if art is None or not self._is_allowed(art):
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
    slot_seq = 0
    slot_cond = asyncio.Condition()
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

    async def _wait_change(seq0: int, timeout: float) -> None:
        if timeout <= 0 or stop.is_set() or slot_seq != seq0:
            return
        async with slot_cond:
            if stop.is_set() or slot_seq != seq0:
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    slot_cond.wait_for(lambda: slot_seq != seq0 or stop.is_set()),
                    timeout=min(timeout, 0.25),
                )

    async def _run_worker(iid: str) -> None:
        nonlocal in_flight, slot_seq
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
            slot_seq += 1
            async with slot_cond:
                slot_cond.notify_all()

    try:
        while not stop.is_set():
            seq0 = slot_seq
            free_slots = max_workers - in_flight
            if free_slots <= 0:
                await _wait_change(seq0, 1.0)
                continue

            ids = scheduler.due_ids(limit=free_slots)
            if not ids:
                _flush_deferred_log()
                await _wait_change(seq0, min(scheduler.next_due_in(), 1.0))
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
                await _wait_change(seq0, min(scheduler.next_due_in(), 1.0))
    finally:
        _flush_deferred_log(force=True)
        tasks_snapshot = list(active_tasks)
        if tasks_snapshot:
            try:
                _done, pending = await asyncio.wait(
                    tasks_snapshot, timeout=max(0.05, shutdown_timeout)
                )
            except BaseException:
                pending = set(tasks_snapshot)
            for task in pending:
                task.cancel()
            for task in tasks_snapshot:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
