"""Seasonality: activation, wrap/leap dates, window, weight, dip buy, transitions."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from analytics.seasonality import SeasonEngine
from config.seasons import SeasonConfig, SeasonRegistry
from models.events import EventType


class FakeStore:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)

    async def keys_with_prefix(self, prefix):
        return {k for k in self.data if k.startswith(prefix)}


class FakePreseasonProvider:
    def __init__(self, avg):
        self._avg = avg

    async def avg_before(self, item_id, quality, upgrade, hours_back, season_hours):
        return self._avg


class FakeRegistry:
    def __init__(self, seasons):
        self._s = seasons

    def seasons_for(self, item_id, day, *, active_only: bool = True):
        if active_only:
            return [s for s in self._s if item_id in s.item_ids and s.contains(day)]
        return [s for s in self._s if item_id in s.item_ids]

    def active_at(self, day):
        return [s for s in self._s if s.contains(day)]

    def seasonal_item_ids(self, day):
        out = set()
        for s in self.active_at(day):
            out.update(s.item_ids)
        return out

    def upcoming(self, day, within_days):
        return []

    def all(self):
        return list(self._s)


WINTER = SeasonConfig(
    name="winter", start="12-01", end="02-28", active=True, item_ids=("opal", "iney")
)


class TestSeasonDates:
    def test_wrap_around_new_year(self):
        assert WINTER.contains(date(2026, 1, 15))
        assert WINTER.contains(date(2026, 12, 15))
        assert not WINTER.contains(date(2026, 6, 15))

    def test_leap_clamp(self):
        season = SeasonConfig(name="s", start="02-28", end="02-29", item_ids=())
        assert season.contains(date(2025, 2, 28))  # non-leap year clamps 29 -> 28

    def test_mm_dd_validation(self):
        try:
            SeasonConfig(name="bad", start="13-01", end="02-01")
            raise AssertionError("should have raised")
        except Exception:
            pass


class TestSeasonEngine:
    def setup_method(self):
        self.reg = FakeRegistry([WINTER])
        self.engine = SeasonEngine(
            self.reg,
            prewarn_days=7,
            seasonal_window_days=14,
            dip_buy_pct=30.0,
            fast_adapt_weight=3.0,
            default_window_days=30,
        )

    def test_activation(self):
        assert self.engine.is_seasonal("opal", date(2026, 1, 10))
        assert not self.engine.is_seasonal("opal", date(2026, 7, 10))
        assert not self.engine.is_seasonal("other", date(2026, 1, 10))

    def test_seasonal_window_and_3_phases(self):
        # Phase 1: day 5 (<=14d) -> 3d, w=4.0, bonus=+6, mult=1.0
        d5 = date(2025, 12, 6)
        assert self.engine.history_window_days("opal", d5) == 3
        assert self.engine.adapt_weight("opal", d5) == 4.0
        assert self.engine.points_bonus("opal", d5) == 6.0
        assert self.engine.threshold_multiplier("opal", d5) == 1.0

        # Phase 1: day 45 (15..90d) -> 10d, w=4.0, bonus=+6
        d45 = date(2026, 1, 15)
        assert self.engine.history_window_days("opal", d45) == 10
        assert self.engine.adapt_weight("opal", d45) == 4.0
        assert self.engine.points_bonus("opal", d45) == 6.0

        # Phase 2: day 130 (91..180d) -> 14d, w=2.5, bonus=+2, mult=1.0
        d130 = date(2026, 4, 10)
        assert self.engine.history_window_days("opal", d130) == 14
        assert self.engine.adapt_weight("opal", d130) == 2.5
        assert self.engine.points_bonus("opal", d130) == 2.0
        assert self.engine.threshold_multiplier("opal", d130) == 1.0

        # Phase 3: day 220 (>180d) -> 14d, w=2.0, bonus=-1, mult=1.15
        d220 = date(2026, 7, 9)
        assert self.engine.history_window_days("opal", d220) == 14
        assert self.engine.adapt_weight("opal", d220) == 2.0
        assert self.engine.points_bonus("opal", d220) == -1.0
        assert self.engine.threshold_multiplier("opal", d220) == 1.15

        # Non-seasonal item -> defaults
        assert self.engine.history_window_days("other", d45) == 30
        assert self.engine.adapt_weight("other", d45) == 1.0
        assert self.engine.points_bonus("other", d45) == 0.0
        assert self.engine.threshold_multiplier("other", d45) == 1.0

    async def test_dip_buy(self):
        provider = FakePreseasonProvider(avg=1000.0)
        day = date(2026, 1, 10)
        event = await self.engine.check_dip_buy(provider, "opal", 4, 0, 650.0, day=day)
        assert event is not None
        assert event.event_type == EventType.SEASON_DIP_BUY
        no_event = await self.engine.check_dip_buy(provider, "opal", 4, 0, 750.0, day=day)
        assert no_event is None

    async def test_dip_buy_not_seasonal(self):
        provider = FakePreseasonProvider(avg=1000.0)
        assert (
            await self.engine.check_dip_buy(provider, "opal", 4, 0, 100.0, day=date(2026, 7, 1))
            is None
        )

    async def test_dip_buy_no_preseason_avg(self):
        provider = FakePreseasonProvider(avg=None)
        assert (
            await self.engine.check_dip_buy(provider, "opal", 4, 0, 100.0, day=date(2026, 1, 10))
            is None
        )

    def test_seasonal_drop_event(self):
        event = self.engine.seasonal_drop_event("opal", 4, 0, 25.0, day=date(2026, 1, 10))
        assert event is not None and event.event_type == EventType.SEASONAL_DROP
        assert self.engine.seasonal_drop_event("opal", 4, 0, 25.0, day=date(2026, 7, 1)) is None


class TestTransitions:
    async def test_season_start_and_end(self):
        reg = SeasonRegistry.__new__(SeasonRegistry)  # bypass file loading
        reg._seasons = [WINTER]
        engine = SeasonEngine(reg, prewarn_days=7)
        store = FakeStore()

        # season start
        events = await engine.check_transitions(store, day=date(2026, 1, 10))
        assert any(e.event_type == EventType.SEASON_START for e in events)
        # not fired twice
        events = await engine.check_transitions(store, day=date(2026, 1, 11))
        assert not any(e.event_type == EventType.SEASON_START for e in events)

        # season end
        events = await engine.check_transitions(store, day=date(2026, 3, 5))
        assert any(e.event_type == EventType.SEASON_END for e in events)

    async def test_prewarn(self):
        class RegWithUpcoming(FakeRegistry):
            def upcoming(self, day, within_days):
                return [WINTER] if day == date(2026, 11, 25) else []

            def active_at(self, day):
                return []

            def all(self):
                return [WINTER]

        engine = SeasonEngine(RegWithUpcoming([WINTER]), prewarn_days=7)
        store = FakeStore()
        events = await engine.check_transitions(store, day=date(2026, 11, 25))
        assert any(e.event_type == EventType.SEASON_PREWARN for e in events)
        # once only
        events = await engine.check_transitions(store, day=date(2026, 11, 25))
        assert not any(e.event_type == EventType.SEASON_PREWARN for e in events)


async def test_seasons_yaml_cleaned_and_nerf_reset_protection(
    session_factory, tmp_path: Path
) -> None:
    from datetime import UTC, datetime, timedelta

    from analytics.meta import MetaThresholds, check_meta_exit
    from config.artifacts import ArtifactConfig, ArtifactRegistry
    from config.seasons import SeasonRegistry
    from config.settings import Settings
    from database.repositories.history import HistoryRepository
    from database.repositories.misc import MetaStateRepository
    from metrics.metrics import MetricsCollector
    from notify.feed import NotificationBus
    from scanner.engine import AuctionScanner

    # 1. config/seasons.yaml has only active 75 artifacts (no deleted ids)
    art_reg = ArtifactRegistry(Path("config/artifacts.yaml"))
    sea_reg = SeasonRegistry(Path("config/seasons.yaml"))
    valid_ids = set(art_reg.ids())
    for s_cfg in sea_reg.all():
        assert set(s_cfg.item_ids) <= valid_ids

    # 2. nerfed_at cuts off pre-nerf sales in scanner
    nerf_time = datetime.now(UTC) - timedelta(hours=1)
    async with session_factory() as ses:
        repo = HistoryRepository(ses)
        for i in range(15):
            await repo.add_sale(
                "rn1z", 4, 0, 5_000_000.0, created_at=nerf_time - timedelta(hours=2 + i)
            )
        await ses.commit()

    art_nerfed = ArtifactConfig(
        item_id="rn1z", name="Opal", tier="S", min_quality=2, nerfed_at=nerf_time
    )
    reg_custom = ArtifactRegistry(Path("config/artifacts.yaml"))
    reg_custom._by_id["rn1z"] = art_nerfed
    s = Settings(_env_file=None, chart_enabled=False, min_sample_size=5)
    db = type("DB", (), {"session": lambda self, **_kw: session_factory()})()
    lots = [{"id": "n1", "buyoutPrice": 1_000_000, "amount": 1, "additional": {"qlt": 4, "ptn": 0}}]
    client = type(
        "Cli",
        (),
        {"get_lots": lambda self, *_a, **_kw: __import__("asyncio").sleep(0, result=lots)},
    )()
    scanner = AuctionScanner(
        settings=s,
        db=db,  # type: ignore[arg-type]
        client=client,  # type: ignore[arg-type]
        registry=reg_custom,
        seasons=SeasonEngine(sea_reg),
        bus=NotificationBus(db),  # type: ignore[arg-type]
        metrics=MetricsCollector(enabled=False),
    )
    received: list = []
    scanner.bus.subscribe(lambda ev: received.append(ev) or __import__("asyncio").sleep(0))
    await scanner.scan_item("rn1z")
    await scanner.drain()
    # Pre-nerf 5M sales are ignored -> sample size is 0 -> no false profit alert
    assert received == []

    # 3. Seasonal item keeps invalidated lock from check_meta_exit (NERF_RESET)
    async with session_factory() as ses:
        await MetaStateRepository(ses).set("invalid:rn1z:4:0", "5000000")
        for i in range(10):
            await HistoryRepository(ses).add_sale(
                "rn1z", 4, 0, 5_000_000.0, created_at=datetime.now(UTC) - timedelta(minutes=10 + i)
            )
        await ses.commit()
    await scanner.scan_item("rn1z")
    await scanner.drain()
    assert received == []

    # 4. check_meta_exit triggers nerf crash lock when >=5 cheap lots and 6h avg drops >=35%
    class FakeProv:
        async def window_avg(self, item_id, q, u, hours, offset_hours=0):
            return 600.0 if hours == 6 else 1000.0

        async def window_count(self, *a, **kw):
            return 10

        async def spread_pct(self, *a, **kw):
            return 5.0

        def cheap_lots_count(self, item_id, q, u, avg, below_pct):
            return 5 if below_pct >= 35.0 else 0

    class MemStore:
        def __init__(self):
            self.d: dict[str, str] = {}

        async def get(self, k):
            return self.d.get(k)

        async def set(self, k, v):
            self.d[k] = v

        async def delete(self, k):
            self.d.pop(k, None)

        async def keys_with_prefix(self, p):
            return {k for k in self.d if k.startswith(p)}

    st = MemStore()
    ev = await check_meta_exit(
        FakeProv(), st, MetaThresholds(nerf_crash_drop_pct=35.0), "rn1z", 4, 0
    )
    assert ev is not None
    assert "invalid:rn1z:4:0" in st.d
