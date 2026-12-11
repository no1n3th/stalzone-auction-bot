"""Meta rules engine: dump / meta-exit / meta-enter. I/O-free via Protocols."""

from __future__ import annotations

from collections.abc import Set as ABSet
from dataclasses import dataclass
from typing import Protocol

from models.events import EventType, NotificationEvent


class MetaDataProvider(Protocol):
    async def window_avg(
        self, item_id: str, quality: int, upgrade: int, hours: int, offset_hours: int = 0
    ) -> float | None: ...

    async def window_count(
        self, item_id: str, quality: int, upgrade: int, hours: int, offset_hours: int = 0
    ) -> int: ...

    async def spread_pct(
        self, item_id: str, quality: int, upgrade: int, hours: int
    ) -> float | None: ...

    def cheap_lots_count(
        self, item_id: str, quality: int, upgrade: int, avg: float, below_pct: float
    ) -> int: ...


class MetaStateStore(Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def keys_with_prefix(self, prefix: str) -> ABSet[str]: ...


@dataclass(frozen=True)
class MetaThresholds:
    dump_drop_pct: float = 20.0
    dump_window_hours: int = 24
    meta_exit_min_lots: int = 10
    meta_exit_below_avg_pct: float = 25.0
    stabilization_hours: int = 48
    stabilization_max_spread_pct: float = 15.0
    meta_enter_window_hours: int = 6
    meta_enter_surge_pct: float = 50.0
    fast_adapt_weight: float = 3.0
    nerf_crash_drop_pct: float = 35.0


def group_key(item_id: str, quality: int, upgrade: int) -> str:
    return f"{item_id}:{quality}:{upgrade}"


def is_falling(current: float | None, previous: float | None, drop_pct: float) -> bool:
    if current is None or previous is None or previous <= 0:
        return False
    return (previous - current) / previous * 100.0 >= drop_pct


async def check_dump(
    provider: MetaDataProvider,
    thresholds: MetaThresholds,
    item_id: str,
    quality: int,
    upgrade: int,
) -> NotificationEvent | None:
    """Avg dropped by >DUMP_DROP_PCT over DUMP_WINDOW_HOURS vs the previous window."""
    window = thresholds.dump_window_hours
    current = await provider.window_avg(item_id, quality, upgrade, hours=window)
    previous = await provider.window_avg(
        item_id, quality, upgrade, hours=window, offset_hours=window
    )
    if is_falling(current, previous, thresholds.dump_drop_pct):
        assert current is not None and previous is not None
        drop = (previous - current) / previous * 100.0
        return NotificationEvent(
            event_type=EventType.DUMP,
            item_id=item_id,
            title=f"Дамп цены: {item_id} q{quality} +{upgrade}",
            fields={
                "quality": quality,
                "upgrade": upgrade,
                "avg_now": round(current, 2),
                "avg_prev": round(previous, 2),
                "drop_pct": round(drop, 1),
            },
        )
    return None


async def check_meta_exit(
    provider: MetaDataProvider,
    store: MetaStateStore,
    thresholds: MetaThresholds,
    item_id: str,
    quality: int,
    upgrade: int,
) -> NotificationEvent | None:
    """>=MIN_LOTS active lots BELOW_AVG_PCT under the average while the average is falling.

    On trigger: notify + invalidate (soft-delete) the average until stabilization.
    """
    key = f"invalid:{group_key(item_id, quality, upgrade)}"
    if await store.get(key) is not None:
        return None  # already invalidated
    window = thresholds.dump_window_hours
    avg = await provider.window_avg(item_id, quality, upgrade, hours=window * 7)
    if avg is None:
        return None
    nerf_cheap = provider.cheap_lots_count(
        item_id, quality, upgrade, avg, thresholds.nerf_crash_drop_pct
    )
    avg_6h = await provider.window_avg(item_id, quality, upgrade, hours=6)
    nerf_triggered = (
        nerf_cheap >= 5
        and avg_6h is not None
        and avg_6h <= avg * (1.0 - thresholds.nerf_crash_drop_pct / 100.0)
    )
    cheap = provider.cheap_lots_count(
        item_id, quality, upgrade, avg, thresholds.meta_exit_below_avg_pct
    )
    if not nerf_triggered:
        if cheap < thresholds.meta_exit_min_lots:
            return None
        current = await provider.window_avg(item_id, quality, upgrade, hours=window)
        previous = await provider.window_avg(
            item_id, quality, upgrade, hours=window, offset_hours=window
        )
        if current is None or previous is None or not (current < previous):
            return None
    else:
        current = avg_6h
    assert current is not None
    await store.set(key, f"{avg}")
    return NotificationEvent(
        event_type=EventType.META_EXIT,
        item_id=item_id,
        title=f"Выход из меты: {item_id} q{quality} +{upgrade}",
        fields={
            "quality": quality,
            "upgrade": upgrade,
            "cheap_lots": cheap,
            "avg": round(avg, 2),
            "avg_now": round(current, 2),
        },
    )


async def check_stabilization(
    provider: MetaDataProvider,
    store: MetaStateStore,
    thresholds: MetaThresholds,
    item_id: str,
    quality: int,
    upgrade: int,
) -> bool:
    """Re-validate an invalidated average: spread of new sales below the cap
    after STABILIZATION_HOURS -> average recomputed and trading resumes."""
    key = f"invalid:{group_key(item_id, quality, upgrade)}"
    if await store.get(key) is None:
        return False
    spread = await provider.spread_pct(
        item_id, quality, upgrade, hours=thresholds.stabilization_hours
    )
    if spread is None:
        return False
    if spread <= thresholds.stabilization_max_spread_pct:
        await store.delete(key)
        return True
    return False


async def check_meta_enter(
    provider: MetaDataProvider,
    thresholds: MetaThresholds,
    item_id: str,
    quality: int,
    upgrade: int,
) -> NotificationEvent | None:
    """Sales surge: window count grew by >=SURGE_PCT vs the previous window."""
    window = thresholds.meta_enter_window_hours
    current = await provider.window_count(item_id, quality, upgrade, hours=window)
    previous = await provider.window_count(
        item_id, quality, upgrade, hours=window, offset_hours=window
    )
    if previous <= 0 or current <= 0:
        return None
    surge = (current - previous) / previous * 100.0
    if surge >= thresholds.meta_enter_surge_pct:
        return NotificationEvent(
            event_type=EventType.META_ENTER,
            item_id=item_id,
            title=f"Вход в мету: {item_id} q{quality} +{upgrade}",
            fields={
                "quality": quality,
                "upgrade": upgrade,
                "sales_now": current,
                "sales_prev": previous,
                "surge_pct": round(surge, 1),
                "fast_adapt_weight": thresholds.fast_adapt_weight,
            },
        )
    return None


async def evaluate_group(
    provider: MetaDataProvider,
    store: MetaStateStore,
    thresholds: MetaThresholds,
    item_id: str,
    quality: int,
    upgrade: int,
    suppress_meta: bool = False,
) -> list[NotificationEvent]:
    """Run all rules for one (item, quality, upgrade) group.

    suppress_meta=True (seasonal items): dump/meta-exit are suppressed and
    re-emitted by the caller as seasonal events.
    """
    events: list[NotificationEvent] = []
    if not suppress_meta:
        dump = await check_dump(provider, thresholds, item_id, quality, upgrade)
        if dump is not None:
            events.append(dump)
        exit_event = await check_meta_exit(provider, store, thresholds, item_id, quality, upgrade)
        if exit_event is not None:
            events.append(exit_event)
    await check_stabilization(provider, store, thresholds, item_id, quality, upgrade)
    enter = await check_meta_enter(provider, thresholds, item_id, quality, upgrade)
    if enter is not None:
        events.append(enter)
    return events
