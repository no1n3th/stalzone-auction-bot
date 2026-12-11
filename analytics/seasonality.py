"""Seasonality engine: seasonal windows, fast adapt, dip-buy, transitions."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Set as ABSet
from datetime import UTC, date, datetime
from typing import Protocol

from config.seasons import SeasonConfig, SeasonRegistry
from models.events import EventType, NotificationEvent

#: Human-readable (Russian) season names — live notifications used to leak
#: the raw English keys ("winter", "spring") into the channel feed.
SEASON_RU: dict[str, str] = {
    "winter": "Зима",
    "spring": "Весна",
    "summer": "Лето",
    "autumn": "Осень",
}


def season_name_ru(name: str) -> str:
    """``winter`` -> ``Зима``; unknown names are returned unchanged."""
    return SEASON_RU.get(str(name).strip().lower(), str(name))


def format_period_days(days: int | float | None) -> str:
    """Analysis window in human Russian form: ``14`` -> ``14 дн.``."""
    if days is None:
        return "0 дн."
    try:
        n = round(float(days))
    except (TypeError, ValueError):
        n = 0
    return f"{n} дн."


def _artifact_names_fallback() -> dict[str, str]:
    """``item_id -> RU name`` from ``config/artifacts.yaml`` (cached).

    Reuses the notifier loader so season events resolve names even when the
    items DB has not been hydrated yet (first seconds after startup).
    """
    from notify.discord import _fallback_artifact_names

    return _fallback_artifact_names()


def resolve_season_item_names(
    ids: list[object], item_names: dict[str, str] | None = None
) -> list[str]:
    """Season artifact ids -> Russian names via items DB + artifacts config.

    Falls back to ``config/artifacts.yaml`` for every id missing from the
    live ``item_names`` map, so raw codes like ``rn1z`` never reach the card.
    """
    live = item_names or {}
    fallback = _artifact_names_fallback()
    out: list[str] = []
    for raw in ids:
        text = str(raw or "")
        if not text:
            continue
        out.append(str(live.get(text) or fallback.get(text) or text))
    return out


class SeasonStateStore(Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def keys_with_prefix(self, prefix: str) -> ABSet[str]: ...


class PreseasonAvgProvider(Protocol):
    async def avg_before(
        self, item_id: str, quality: int, upgrade: int, hours_back: int, season_hours: int
    ) -> float | None: ...


class SeasonEngine:
    def __init__(
        self,
        registry: SeasonRegistry,
        prewarn_days: int = 7,
        seasonal_window_days: int = 14,
        dip_buy_pct: float = 30.0,
        fast_adapt_weight: float = 3.0,
        default_window_days: int = 30,
    ) -> None:
        self.registry = registry
        self.prewarn_days = prewarn_days
        self.seasonal_window_days = seasonal_window_days
        self.dip_buy_pct = dip_buy_pct
        self.fast_adapt_weight = fast_adapt_weight
        self.default_window_days = default_window_days

    def seasons_for(
        self, item_id: str, day: date | None = None, *, active_only: bool = True
    ) -> list[SeasonConfig]:
        d = day or datetime.now(UTC).date()
        if active_only:
            return self.registry.seasons_for(item_id, d)
        return [s for s in self.registry.all() if item_id in s.item_ids]

    def is_seasonal(self, item_id: str, day: date | None = None) -> bool:
        return bool(self.seasons_for(item_id, day, active_only=True))

    def _cycle_days_since_start(self, item_id: str, day: date | None = None) -> int | None:
        d = day or datetime.now(UTC).date()
        seasons = self.seasons_for(item_id, d, active_only=False)
        if not seasons:
            return None
        return min(max(0, (d - s.last_start(d)).days) for s in seasons)

    def history_window_days(self, item_id: str, day: date | None = None) -> int:
        """3-phase seasonal window: 3d (<=14d) / 10d (15..90d) in season, 14d off-season."""
        days_since = self._cycle_days_since_start(item_id, day)
        if days_since is None:
            return self.default_window_days
        if days_since <= 14:
            return 3
        if days_since <= 90:
            return 10
        return self.seasonal_window_days

    def adapt_weight(self, item_id: str, day: date | None = None) -> float:
        """3-phase seasonal fast-adapt weight: 4.0 (0..90d), 2.5 (91..180d), 2.0 (>180d)."""
        days_since = self._cycle_days_since_start(item_id, day)
        if days_since is None:
            return 1.0
        if days_since <= 90:
            return 4.0
        if days_since <= 180:
            return 2.5
        return 2.0

    def points_bonus(
        self,
        item_id: str,
        day: date | None = None,
        *,
        active_bonus: float = 6.0,
        growth_bonus: float = 2.0,
        decline_bonus: float = -1.0,
    ) -> float:
        days_since = self._cycle_days_since_start(item_id, day)
        if days_since is None:
            return 0.0
        if days_since <= 90:
            return float(active_bonus)
        if days_since <= 180:
            return float(growth_bonus)
        return float(decline_bonus)

    def threshold_multiplier(self, item_id: str, day: date | None = None) -> float:
        days_since = self._cycle_days_since_start(item_id, day)
        if days_since is not None and days_since > 180:
            return 1.15
        return 1.0

    async def check_dip_buy(
        self,
        provider: PreseasonAvgProvider,
        item_id: str,
        quality: int,
        upgrade: int,
        current_price: float,
        day: date | None = None,
    ) -> NotificationEvent | None:
        """Price fell below DIP_BUY_PCT of the preseason average -> buy signal."""
        day = day or datetime.now(UTC).date()
        seasons = self.seasons_for(item_id, day)
        if not seasons:
            return None
        season = seasons[0]
        season_start = season.current_start(day)
        season_hours = max(
            1,
            int(
                (
                    datetime.combine(day, datetime.min.time(), tzinfo=UTC)
                    - datetime.combine(season_start, datetime.min.time(), tzinfo=UTC)
                ).total_seconds()
                // 3600
            ),
        )
        preseason_avg = await provider.avg_before(
            item_id, quality, upgrade, hours_back=24 * 30, season_hours=season_hours
        )
        if preseason_avg is None or preseason_avg <= 0:
            return None
        dip_line = preseason_avg * (1.0 - self.dip_buy_pct / 100.0)
        if current_price <= dip_line:
            return NotificationEvent(
                event_type=EventType.SEASON_DIP_BUY,
                item_id=item_id,
                title=f"Сезонная просадка (dip buy): {item_id} q{quality} +{upgrade}",
                fields={
                    "season": season_name_ru(season.name),
                    "quality": quality,
                    "upgrade": upgrade,
                    "price": current_price,
                    "preseason_avg": round(preseason_avg, 2),
                    "dip_line": round(dip_line, 2),
                },
            )
        return None

    def seasonal_drop_event(
        self, item_id: str, quality: int, upgrade: int, drop_pct: float, day: date | None = None
    ) -> NotificationEvent | None:
        """Seasonal items: dump is re-emitted as a separate 'seasonal drop' type."""
        seasons = self.seasons_for(item_id, day)
        if not seasons:
            return None
        return NotificationEvent(
            event_type=EventType.SEASONAL_DROP,
            item_id=item_id,
            title=f"Сезонное падение: {item_id} q{quality} +{upgrade}",
            fields={
                "season": season_name_ru(seasons[0].name),
                "quality": quality,
                "upgrade": upgrade,
                "drop_pct": round(drop_pct, 1),
            },
        )

    async def check_transitions(
        self,
        store: SeasonStateStore,
        day: date | None = None,
        item_names: Mapping[str, str] | None = None,
    ) -> list[NotificationEvent]:
        """Season prewarn/start/end notifications, once per occurrence.

        ``items`` are resolved to Russian names right here (live items DB map
        plus the offline ``config/artifacts.yaml`` fallback), so even a
        ``SEASON_START`` fired before hydration never leaks raw ids like
        ``rn1z, wgwz`` into the channel cards.
        """
        day = day or datetime.now(UTC).date()
        events: list[NotificationEvent] = []
        live_names = dict(item_names or {})

        for season in self.registry.upcoming(day, self.prewarn_days):
            pre_year = season.next_start(day).year
            key = f"season:prewarn:{season.name}:{pre_year}"
            if await store.get(key) is None:
                await store.set(key, day.isoformat())
                events.append(
                    NotificationEvent(
                        event_type=EventType.SEASON_PREWARN,
                        item_id="",
                        title=f"Скоро сезон: {season_name_ru(season.name)}",
                        fields={
                            "season": season_name_ru(season.name),
                            "starts": season.start,
                            "items": resolve_season_item_names(list(season.item_ids), live_names),
                            "prewarn_days": self.prewarn_days,
                        },
                    )
                )

        active_names = {s.name for s in self.registry.active_at(day)}
        for season in self.registry.all():
            occ_year = season.last_start(day).year
            start_key = f"season:start:{season.name}:{occ_year}"
            end_key = f"season:end:{season.name}:{occ_year}"
            if season.name in active_names:
                if await store.get(start_key) is None:
                    await store.set(start_key, day.isoformat())
                    # Clean, human-readable card: title "Сезонный сдвиг рынка:
                    # {Сезон}" + exactly 3 useful RU fields.  The internal
                    # ``fast_adapt_weight`` coefficient is NOT exposed any more
                    # (it only cluttered live notifications). Item ids are
                    # resolved to Russian names right here via the live items
                    # DB plus the offline config/artifacts.yaml fallback, so
                    # even a SEASON_START fired before hydration never leaks
                    # raw codes like "rn1z, wgwz" into the cards.
                    events.append(
                        NotificationEvent(
                            event_type=EventType.SEASON_START,
                            item_id="",
                            title=f"Сезонный сдвиг рынка: {season_name_ru(season.name)}",
                            fields={
                                "season": season_name_ru(season.name),
                                "period_days": format_period_days(self.seasonal_window_days),
                                "items": resolve_season_item_names(
                                    list(season.item_ids), live_names
                                ),
                            },
                        )
                    )
            else:
                # season ended if it had started this year but is not active now
                if await store.get(start_key) is not None and await store.get(end_key) is None:
                    await store.set(end_key, day.isoformat())
                    events.append(
                        NotificationEvent(
                            event_type=EventType.SEASON_END,
                            item_id="",
                            title=f"Сезон завершён: {season_name_ru(season.name)}",
                            fields={
                                "season": season_name_ru(season.name),
                                "items": resolve_season_item_names(
                                    list(season.item_ids), live_names
                                ),
                                "note": "стандартные правила восстановлены",
                            },
                        )
                    )
        return events
