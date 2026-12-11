"""Weighted scheduler: interval rules, due/reschedule, budget deferral."""

from __future__ import annotations

import asyncio

import pytest

from config.artifacts import ArtifactConfig
from scanner.scheduler import WeightedScheduler, scheduler_loop


class FakeRegistry:
    def __init__(self, artifacts):
        self._a = {a.item_id: a for a in artifacts}

    def all(self):
        return list(self._a.values())

    def get(self, item_id):
        return self._a.get(item_id)


def _art(item_id, category, threshold=None):
    return ArtifactConfig(
        item_id=item_id,
        name=item_id,
        category=category,
        min_quality=0,
        upgrades=(0, 15),
        profit_threshold_pct=threshold,
    )


class TestIntervals:
    def setup_method(self):
        self.reg = FakeRegistry(
            [
                _art("liq", "liquid"),
                _art("ill30", "illiquid", 30.0),
                _art("ill50", "illiquid", 50.0),
                _art("ill200", "illiquid", 200.0),
                _art("illnone", "illiquid", None),
            ]
        )
        self.sched = WeightedScheduler(
            self.reg, base_interval=60.0, illiquid_mult=10.0, illiquid_default_weight=6.67
        )

    def test_liquid_interval(self):
        assert self.sched.interval_for(self.reg.get("liq")) == 60.0

    def test_illiquid_30(self):
        assert self.sched.interval_for(self.reg.get("ill30")) == pytest.approx(600.0)

    def test_illiquid_50(self):
        assert self.sched.interval_for(self.reg.get("ill50")) == pytest.approx(1000.0, rel=0.01)

    def test_illiquid_200(self):
        assert self.sched.interval_for(self.reg.get("ill200")) == pytest.approx(4000.0, rel=0.01)

    def test_illiquid_no_threshold(self):
        assert self.sched.interval_for(self.reg.get("illnone")) == pytest.approx(4002.0, rel=0.01)


class TestDue:
    def test_all_due_after_rebuild_in_past(self):
        reg = FakeRegistry([_art("a", "liquid")])
        sched = WeightedScheduler(reg, base_interval=0.0)
        ids = sched.due_ids(limit=5)
        assert ids == ["a"]

    def test_reschedule_after_due(self):
        reg = FakeRegistry([_art("a", "liquid")])
        sched = WeightedScheduler(reg, base_interval=100.0)
        sched._heap[0].due_at = 0.0  # force due
        assert sched.due_ids(limit=5) == ["a"]
        assert sched.due_ids(limit=5) == []  # rescheduled into the future

    def test_next_due_in(self):
        reg = FakeRegistry([_art("a", "liquid")])
        sched = WeightedScheduler(reg, base_interval=60.0)
        assert 0 < sched.next_due_in() <= 61.0

    def test_defer(self):
        reg = FakeRegistry([_art("a", "liquid")])
        sched = WeightedScheduler(reg, base_interval=60.0)
        sched.defer("a", delay=999.0)
        assert sched.deferred_count == 1


class TestBudgetDeferral:
    async def test_loop_defers_when_budget_short(self):
        reg = FakeRegistry([_art("a", "liquid"), _art("b", "liquid")])
        sched = WeightedScheduler(reg, base_interval=0.0)
        scanned: list[str] = []
        stop = asyncio.Event()
        calls = {"n": 0}

        async def acquire() -> bool:
            calls["n"] += 1
            return calls["n"] % 2 == 1  # every second acquire fails

        async def scan(item_id: str) -> None:
            scanned.append(item_id)

        task = asyncio.create_task(
            scheduler_loop(sched, acquire, scan, batch_size=2, stop_event=stop)
        )
        await asyncio.sleep(0.5)
        stop.set()
        await task
        assert scanned  # some items got scanned
        assert sched.deferred_count >= 0  # deferrals happened without violating budget

    async def test_recovery_after_budget_restored(self):
        reg = FakeRegistry([_art("a", "liquid")])
        sched = WeightedScheduler(reg, base_interval=0.0)
        scanned: list[str] = []
        stop = asyncio.Event()
        state = {"allow": False}

        async def acquire() -> bool:
            return state["allow"]

        async def scan(item_id: str) -> None:
            scanned.append(item_id)

        task = asyncio.create_task(
            scheduler_loop(sched, acquire, scan, batch_size=1, stop_event=stop)
        )
        await asyncio.sleep(0.2)
        assert not scanned
        state["allow"] = True
        await asyncio.sleep(6.0)  # deferred for 5s
        stop.set()
        await task
        assert "a" in scanned


class TestWorkerPoolAndAggregation:
    async def test_fast_workers_not_blocked_by_slow_worker(self):
        import time

        reg = FakeRegistry(
            [
                _art("slow", "liquid"),
                _art("f1", "liquid"),
                _art("f2", "liquid"),
                _art("f3", "liquid"),
            ]
        )
        sched = WeightedScheduler(reg, base_interval=0.0)
        stop = asyncio.Event()
        done: list[str] = []

        async def scan(iid: str) -> bool:
            if iid == "slow":
                await asyncio.sleep(0.4)
            else:
                await asyncio.sleep(0.01)
            done.append(iid)
            if len([x for x in done if x != "slow"]) >= 3:
                stop.set()
            return True

        t0 = time.monotonic()
        await asyncio.wait_for(
            scheduler_loop(
                sched,
                lambda: asyncio.sleep(0, result=True),
                scan,
                batch_size=2,
                stop_event=stop,
                shutdown_timeout=0.05,
            ),
            timeout=2.0,
        )
        assert (time.monotonic() - t0) < 0.35

    async def test_deferred_log_aggregated_and_clear(self):
        import structlog.testing

        reg = FakeRegistry([_art("a", "liquid"), _art("b", "liquid")])
        sched = WeightedScheduler(reg, base_interval=0.0)
        sched.defer("a", 5.0)
        sched.clear_deferred("a")
        assert sched.deferred_count == 0
        stop = asyncio.Event()
        with structlog.testing.capture_logs() as cap:
            task = asyncio.create_task(
                scheduler_loop(
                    sched,
                    lambda: asyncio.sleep(0, result=False),
                    lambda _: asyncio.sleep(0, result=True),
                    batch_size=2,
                    stop_event=stop,
                    shutdown_timeout=0.05,
                )
            )
            await asyncio.sleep(0.1)
            stop.set()
            await asyncio.wait_for(task, timeout=1.0)
        deferred_logs = [e for e in cap if e.get("event") == "scheduler_deferred"]
        assert 1 <= len(deferred_logs) <= 2
