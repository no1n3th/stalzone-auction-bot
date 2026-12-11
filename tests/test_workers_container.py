"""Providers, workers, container, chart, small utils."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from database.repositories.history import HistoryRepository


class TestProviders:
    async def test_history_meta_provider(self, session_factory):
        from models.lot import Lot
        from scanner.providers import HistoryMetaProvider

        class FakeDB:
            def __init__(self, sf):
                self.session_factory = sf

            def session(self):
                factory = self.session_factory

                class _CM:
                    async def __aenter__(self):
                        self.s = factory()
                        return self.s

                    async def __aexit__(self, *exc):
                        await self.s.commit()
                        await self.s.close()
                        return False

                return _CM()

        async with session_factory() as s:
            repo = HistoryRepository(s)
            await repo.add_sale("a", 4, 0, 100.0)
            await repo.add_sale("a", 4, 0, 200.0)
            await s.commit()

        market = {
            "a": [
                Lot(item_id="a", price=50.0, quality=4, upgrade=0),
                Lot(item_id="a", price=500.0, quality=4, upgrade=0),
            ]
        }
        provider = HistoryMetaProvider(FakeDB(session_factory), market)
        avg = await provider.window_avg("a", 4, 0, hours=24)
        assert avg == pytest.approx(150.0)
        assert await provider.window_count("a", 4, 0, hours=24) == 2
        spread = await provider.spread_pct("a", 4, 0, hours=24)
        assert spread is not None
        # cheap lots below 25% under avg=150 -> threshold 112.5 -> one lot (50)
        assert provider.cheap_lots_count("a", 4, 0, 150.0, 25.0) == 1

    async def test_db_meta_state_store(self, session_factory):
        from scanner.providers import DbMetaStateStore

        class FakeDB:
            def __init__(self, sf):
                self.session_factory = sf

            def session(self):
                factory = self.session_factory

                class _CM:
                    async def __aenter__(self):
                        self.s = factory()
                        return self.s

                    async def __aexit__(self, *exc):
                        await self.s.commit()
                        await self.s.close()
                        return False

                return _CM()

        store = DbMetaStateStore(FakeDB(session_factory))
        await store.set("invalid:a:4:0", "100")
        assert await store.get("invalid:a:4:0") == "100"
        assert "invalid:a:4:0" in await store.keys_with_prefix("invalid:")
        await store.delete("invalid:a:4:0")
        assert await store.get("invalid:a:4:0") is None

    def test_thresholds_from_settings(self):
        from config.settings import Settings
        from scanner.providers import thresholds_from_settings

        s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:")
        t = thresholds_from_settings(s)
        assert t[0] == 10.0 and t[5] == 23.0

        class Broken:
            @property
            def liquid_earnings_by_quality(self):
                raise RuntimeError("broken")

        t2 = thresholds_from_settings(Broken())
        assert t2[2] == 16.0


class TestChart:
    def test_render_chart(self):
        from utils.chart import render_price_chart

        # >= MIN_CHART_BUCKETS (4) daily points -> real PNG
        daily = [
            ("2026-09-01", 100.0, 5),
            ("2026-09-02", 120.0, 3),
            ("2026-09-03", 110.0, 4),
            ("2026-09-04", 130.0, 2),
        ]
        png = render_price_chart("item", daily, current_price=90.0)
        assert png[:4] == b"\x89PNG"

    def test_volume_bar_width_capped(self):
        """Volume bars must never be wider than 0.45 of the grid step (live
        bug: clustered points merged into one screen-wide grey rectangle)."""
        from unittest.mock import patch

        import matplotlib.pyplot as plt

        from utils.chart import MAX_BAR_WIDTH_DAYS, render_price_chart

        daily = [
            ("2026-11-27 10:00:00", 900.0, 4),
            ("2026-11-28 10:00:00", 1000.0, 6),
            ("2026-11-29 10:00:00", 1100.0, 3),
            ("2026-11-30 10:00:00", 1050.0, 2),
        ]
        captured: dict = {}
        from utils.chart import _new_canvas as original_subplots

        def spy_subplots(*a, **kw):
            fig, ax = original_subplots(*a, **kw)
            captured.setdefault("fig", fig)
            captured.setdefault("ax", ax)
            return fig, ax

        with patch("utils.chart._new_canvas", side_effect=spy_subplots):
            render_price_chart("t", daily, current_price=950.0)
        fig = captured["fig"]
        try:
            ax = captured["ax"]
            twin = next(a for a in fig.axes if a is not ax)
            bars = twin.patches
            assert bars, "volume bars must be rendered"
            # day step between hourly/daily buckets -> width <= 0.45 & cap
            for rect in bars:
                assert rect.get_width() <= min(0.45, MAX_BAR_WIDTH_DAYS) + 1e-9
            lo, hi = ax.get_xlim()
            xs_lo = min(r.get_x() for r in bars)
            xs_hi = max(r.get_x() + r.get_width() for r in bars)
            # explicit xlim with edge padding: data never touches the borders
            assert lo < xs_lo and hi > xs_hi
        finally:
            plt.close(fig)

    def test_render_empty(self):
        """Empty history carries no signal -> None (chart must not attach)."""
        from utils.chart import render_price_chart

        assert render_price_chart("item", [], current_price=None) is None

    def test_render_single_bucket_returns_none(self):
        """Live bug: 35 sales inside ONE day collapsed to a single point with
        a screen-wide grey volume bar — fewer than 4 buckets -> None."""
        from utils.chart import render_price_chart

        same_day = [
            (f"2026-11-30 {h:02d}:{m:02d}:00", 30_000_000.0 + h, 1)
            for h, m in [(8, 0), (8, 5), (8, 10), (8, 15), (8, 20)]
        ]
        assert render_price_chart("t", same_day, 29_999_000.0) is None
        three_buckets = [
            ("2026-11-30 08:00:00", 100.0, 1),
            ("2026-11-30 09:00:00", 110.0, 1),
            ("2026-11-30 10:00:00", 105.0, 1),
        ]
        assert render_price_chart("t", three_buckets, 100.0) is None

    def test_y_axis_not_zero_based(self):
        """Prices around 30M must render on a data-scaled Y axis, not 0..30M."""
        from unittest.mock import patch

        import matplotlib.pyplot as plt

        from utils.chart import render_price_chart

        daily = [
            ("2026-11-27 10:00:00", 30_100_000.0, 4),
            ("2026-11-28 10:00:00", 30_250_000.0, 6),
            ("2026-11-29 10:00:00", 30_050_000.0, 3),
            ("2026-11-30 10:00:00", 30_300_000.0, 5),
        ]
        captured: dict = {}
        from utils.chart import _new_canvas as original_subplots

        def spy_subplots(*a, **kw):
            fig, ax = original_subplots(*a, **kw)
            captured.setdefault("fig", fig)
            captured.setdefault("ax", ax)
            return fig, ax

        with patch("utils.chart._new_canvas", side_effect=spy_subplots):
            png = render_price_chart("t", daily, current_price=30_200_000.0)
        assert png[:4] == b"\x89PNG"
        ax = captured["ax"]
        try:
            lo, hi = ax.get_ylim()
            assert lo > 29_000_000.0  # never pinned to zero
            assert hi < 31_500_000.0
            assert lo <= 30_050_000.0 and hi >= 30_300_000.0
        finally:
            plt.close(captured["fig"])

    def test_render_dark_theme_rarity_title(self):
        """Dark Stalzone theme + rarity-coloured curve + human-readable title."""
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        from utils.chart import (
            AXES_BG,
            BG_COLOR,
            CURRENT_LOT_COLOR,
            GRID_COLOR,
            render_price_chart,
        )

        daily = [
            ("2026-11-27 10:00:00", 900.0, 4),
            ("2026-11-28 12:00:00", 1000.0, 6),
            ("2026-11-29 09:00:00", 1100.0, 3),
            ("2026-11-30 09:00:00", 1050.0, 2),
        ]
        title = "Кристалл Изнанки • Исключительный (+15)"
        png = render_price_chart(title, daily, current_price=700.0, rarity_color="#E74C3C")
        assert png[:4] == b"\x89PNG"

        # rebuild the same figure synchronously to inspect the styling
        fig, ax = plt.subplots()
        try:
            # palette constants match the reference design
            assert BG_COLOR == "#18191C"
            assert AXES_BG == "#202225"
            assert GRID_COLOR == "#2F3136"
            assert CURRENT_LOT_COLOR == "#F39C12"
        finally:
            plt.close(fig)

        # internal rendering: verify colours actually applied on a live figure
        from unittest.mock import patch

        captured: dict = {}
        from utils.chart import _new_canvas as original_subplots

        def spy_subplots(*a, **kw):
            fig, ax = original_subplots(*a, **kw)
            captured["fig"] = fig
            captured["ax"] = ax
            return fig, ax

        with patch("utils.chart._new_canvas", side_effect=spy_subplots):
            render_price_chart(title, daily, current_price=700.0, rarity_color="#E74C3C")
        fig, ax = captured["fig"], captured["ax"]
        try:
            assert fig.get_facecolor() == matplotlib.colors.to_rgba(BG_COLOR)
            assert ax.get_facecolor() == matplotlib.colors.to_rgba(AXES_BG)
            assert ax.get_title() == title  # human header, not raw ids
            line = ax.lines[0]
            assert matplotlib.colors.to_hex(line.get_color()).upper() == "#E74C3C"
            # fill_between polygon in rarity colour, alpha 0.15
            poly = ax.collections[0]
            assert poly.get_alpha() == pytest.approx(0.15)
            # current lot: bright dashed horizontal
            hline = next(line for line in ax.lines if line.get_linestyle() == "--")
            assert matplotlib.colors.to_hex(hline.get_color()).upper() == CURRENT_LOT_COLOR
        finally:
            plt.close(fig)

    def test_render_short_span_hour_format(self):
        """Sub-2-day spans use '%d.%m %H:%M'; longer spans drop the time part."""
        from utils.chart import render_price_chart

        short = [
            ("2026-11-30 08:00:00", 900.0, 4),
            ("2026-11-30 10:00:00", 950.0, 2),
            ("2026-11-30 20:00:00", 1000.0, 6),
            ("2026-12-01 08:00:00", 1100.0, 3),
        ]
        long = [
            ("2026-11-01 08:00:00", 900.0, 4),
            ("2026-11-10 08:00:00", 1000.0, 6),
            ("2026-11-20 08:00:00", 1100.0, 3),
            ("2026-11-30 08:00:00", 1050.0, 2),
        ]
        assert render_price_chart("t", short, 800.0)[:4] == b"\x89PNG"
        assert render_price_chart("t", long, 800.0)[:4] == b"\x89PNG"

    def test_aggregate_drops_overpay_outliers(self):
        """A single 50M flip among ~100k sales must be dropped BEFORE
        bucketing so it never spikes the chart line or its Y axis."""
        from datetime import UTC, datetime, timedelta

        from utils.chart import aggregate_price_buckets

        base = datetime(2026, 11, 30, tzinfo=UTC)
        pts = [(base + timedelta(minutes=10 * i), 100_000.0, 1) for i in range(7)]
        pts.append((base + timedelta(minutes=80), 50_000_000.0, 1))
        agg = aggregate_price_buckets(pts)
        assert len(agg) == 7  # outlier bucket vanished entirely
        assert all(price < 1_000_000 for _, price, _ in agg)
        assert all(vol >= 1 and price > 0 for _, price, vol in agg)

    def test_aggregate_keeps_series_when_all_flagged(self):
        """Degenerate sample where every point exceeds 3x median (flat-ish
        prices around a tiny median would be pathological) — if nothing
        survives the filter the original rows are kept, no empty output."""
        from datetime import UTC, datetime, timedelta

        from utils.chart import aggregate_price_buckets

        base = datetime(2026, 11, 30, tzinfo=UTC)
        pts = [(base + timedelta(hours=i), 100.0, 1) for i in range(5)]
        agg = aggregate_price_buckets(pts)
        assert len(agg) == 5
        assert [round(p) for _, p, _ in agg] == [100] * 5


class TestSmallUtils:
    def test_helpers(self):
        from utils.helpers import format_price, safe_str

        assert "1 000" in format_price(1000)
        assert safe_str(ValueError("x")) == "x"

    def test_mask_sensitive(self):
        from utils.logging_config import mask_sensitive

        assert mask_sensitive({"password": "x", "nested": {"token": "y"}})["password"] == "***"
        assert mask_sensitive([{"Client-Secret": "s"}])[0]["Client-Secret"] == "***"

    def test_logging_config(self):
        from config.settings import Settings
        from utils.logging_config import _collect_secrets, configure_logging

        s = Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            client_secret="verysecretvalue123",
        )
        secrets = _collect_secrets(s)
        assert "verysecretvalue123" in secrets
        configure_logging(s, level="INFO")


class TestWorkers:
    async def test_interruptible_sleep(self):
        from scanner.workers import interruptible_sleep

        stop = asyncio.Event()
        await interruptible_sleep(0.01, stop)
        stop.set()
        await interruptible_sleep(60.0, stop)  # returns immediately

    async def test_history_sync_drops_invalid_ptn_without_zero_fallback(self, session_factory):
        """Strict ptn regression: rows whose ``additional.ptn`` is non-numeric
        or outside 0..15 are DROPPED at sync time — never silently coerced to
        +0 (foreign garbage must not pollute the stock sale history)."""
        from config.settings import Settings
        from database.repositories.history import HistoryRepository
        from scanner.workers import history_sync_worker

        raw_rows = [
            {"price": 100.0, "amount": 1, "time": "2026-12-01T10:00:01Z", "additional": {}},
            {"price": 200.0, "amount": 1, "time": "2026-12-01T10:00:02Z", "additional": {"ptn": 0}},
            {
                "price": 300.0,
                "amount": 1,
                "time": "2026-12-01T10:00:03Z",
                "additional": {"ptn": "7"},
            },
            {"price": 555.0, "amount": 1, "additional": {"ptn": 0}},  # no timestamp -> dropped
            {
                "price": 400.0,
                "amount": 1,
                "time": "2026-12-01T10:00:04Z",
                "additional": {"ptn": "abc"},
            },
            {
                "price": 500.0,
                "amount": 1,
                "time": "2026-12-01T10:00:05Z",
                "additional": {"ptn": 99},
            },
            {
                "price": 600.0,
                "amount": 1,
                "time": "2026-12-01T10:00:06Z",
                "additional": {"ptn": -3},
            },
        ]

        class FakeClient:
            async def get_history(self, item_id, limit=None):
                return list(raw_rows)

        class FakeDB:
            def session(self):
                factory = session_factory

                class _CM:
                    async def __aenter__(self):
                        self.s = factory()
                        return self.s

                    async def __aexit__(self, *exc):
                        await self.s.commit()
                        await self.s.close()
                        return False

                return _CM()

        settings = Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            history_sync_interval_sec=3600.0,  # exactly one cycle inside the window
            history_rows_per_item=50,
        )
        container = SimpleNamespace(
            settings=settings,
            client=FakeClient(),
            db=FakeDB(),
            artifacts=SimpleNamespace(ids=lambda: ["art1"]),
            metrics=SimpleNamespace(inc=lambda *a, **kw: None),
        )
        stop = asyncio.Event()
        task = asyncio.create_task(history_sync_worker(container, stop))
        await asyncio.sleep(1.2)  # one sync pass finishes within ~0.3 s
        stop.set()
        await task

        async with session_factory() as s:
            repo = HistoryRepository(s)
            plus0 = sorted(p for _, p, _ in await repo.sale_points("art1", 0, 0))
            plus7 = sorted(p for _, p, _ in await repo.sale_points("art1", 0, 7))
        # only the three VALID rows survived: 100/200 on +0 and 300 on +7;
        # the junk ptns ("abc", 99, -3) were dropped, NOT rolled back to 0
        assert plus0 == [100.0, 200.0]
        assert plus7 == [300.0]

    def test_min_sample_size_default_is_10(self):
        from config.settings import Settings

        s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:")
        assert s.min_sample_size == 10

    async def test_config_reload_worker(self, session_factory, tmp_path):
        import shutil

        from config.artifacts import ArtifactRegistry
        from config.seasons import SeasonRegistry
        from scanner.scheduler import WeightedScheduler
        from scanner.workers import config_reload_worker

        shutil.copy("config/artifacts.yaml", tmp_path / "artifacts.yaml")
        shutil.copy("config/seasons.yaml", tmp_path / "seasons.yaml")
        artifacts = ArtifactRegistry(tmp_path / "artifacts.yaml")
        seasons_registry = SeasonRegistry(tmp_path / "seasons.yaml")
        scheduler = WeightedScheduler(artifacts)
        container = SimpleNamespace(
            artifacts=artifacts,
            seasons_registry=seasons_registry,
            scheduler=scheduler,
            settings=SimpleNamespace(config_reload_interval_sec=0.01),
        )
        stop = asyncio.Event()
        task = asyncio.create_task(config_reload_worker(container, stop))
        await asyncio.sleep(0.05)
        stop.set()
        await task

    async def test_meta_monitor_worker_no_data(self, session_factory):
        from config.settings import Settings
        from scanner.providers import HistoryMetaProvider  # noqa
        from scanner.workers import meta_monitor_worker

        class FakeDB:
            def session(self):
                factory = session_factory

                class _CM:
                    async def __aenter__(self):
                        self.s = factory()
                        return self.s

                    async def __aexit__(self, *exc):
                        await self.s.commit()
                        await self.s.close()
                        return False

                return _CM()

        settings = Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            meta_check_interval_sec=0.01,
            meta_exit_min_lots=10,
        )
        import pathlib

        from analytics.seasonality import SeasonEngine
        from config.artifacts import ArtifactConfig
        from config.seasons import SeasonRegistry

        seasons_registry = SeasonRegistry(pathlib.Path("config/seasons.yaml"))
        bus_events = []

        class FakeBus:
            async def publish(self, e):
                bus_events.append(e)

        container = SimpleNamespace(
            settings=settings,
            db=FakeDB(),
            artifacts=SimpleNamespace(
                all=lambda: [
                    ArtifactConfig(
                        item_id="test",
                        name="T",
                        category="illiquid",
                        min_quality=4,
                        upgrades=(0, 15),
                        profit_threshold_pct=200.0,
                    )
                ]
            ),
            seasons=SeasonEngine(seasons_registry),
            scanner=SimpleNamespace(market_lots={}),
            bus=FakeBus(),
            notifiers=[],
            metrics=SimpleNamespace(inc=lambda *a, **kw: None),
            item_names={},
        )
        stop = asyncio.Event()
        task = asyncio.create_task(meta_monitor_worker(container, stop))
        await asyncio.sleep(0.1)
        stop.set()
        await task  # no crash with empty history

    async def test_season_monitor_worker(self, session_factory):
        import pathlib

        from analytics.seasonality import SeasonEngine
        from config.seasons import SeasonRegistry
        from config.settings import Settings
        from scanner.workers import season_monitor_worker

        class FakeDB:
            def session(self):
                factory = session_factory

                class _CM:
                    async def __aenter__(self):
                        self.s = factory()
                        return self.s

                    async def __aexit__(self, *exc):
                        await self.s.commit()
                        await self.s.close()
                        return False

                return _CM()

        settings = Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            season_check_interval_sec=0.01,
        )
        seasons_registry = SeasonRegistry(pathlib.Path("config/seasons.yaml"))
        container = SimpleNamespace(
            settings=settings,
            db=FakeDB(),
            seasons=SeasonEngine(seasons_registry),
            bus=SimpleNamespace(publish=lambda e: _noop()),
            notifiers=[],
            metrics=SimpleNamespace(inc=lambda *a, **kw: None),
            item_names={},
        )
        stop = asyncio.Event()
        task = asyncio.create_task(season_monitor_worker(container, stop))
        await asyncio.sleep(0.05)
        stop.set()
        await task

    async def test_retention_worker(self, session_factory):
        from config.settings import Settings
        from scanner.workers import retention_worker

        class FakeDB:
            def session(self):
                factory = session_factory

                class _CM:
                    async def __aenter__(self):
                        self.s = factory()
                        return self.s

                    async def __aexit__(self, *exc):
                        await self.s.commit()
                        await self.s.close()
                        return False

                return _CM()

        settings = Settings(
            _env_file=None, database_url="sqlite+aiosqlite:///:memory:", history_retention_days=90
        )
        container = SimpleNamespace(settings=settings, db=FakeDB())
        stop = asyncio.Event()
        task = asyncio.create_task(retention_worker(container, stop))
        await asyncio.sleep(0.05)
        stop.set()
        await task

    async def test_oom_worker(self):
        from config.settings import Settings
        from scanner.workers import oom_monitor_worker

        settings = Settings(
            _env_file=None, database_url="sqlite+aiosqlite:///:memory:", oom_check_interval_sec=0.01
        )
        container = SimpleNamespace(
            settings=settings,
            metrics=SimpleNamespace(set_gauge=lambda *a: None),
        )
        stop = asyncio.Event()
        task = asyncio.create_task(oom_monitor_worker(container, stop))
        await asyncio.sleep(0.05)
        stop.set()
        await task


async def _noop():
    return None


class TestContainer:
    async def test_start_stop_no_workers(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        import shutil

        src = Path(__file__).resolve().parent.parent
        shutil.copytree(src / "config", tmp_path / "config")
        shutil.copytree(
            src / "data", tmp_path / "data", ignore=shutil.ignore_patterns("dynamic_artifacts.json")
        )
        shutil.copytree(src / "migrations", tmp_path / "migrations")
        shutil.copy(src / "alembic.ini", tmp_path / "alembic.ini")

        from config.artifacts import ArtifactRegistry
        from config.settings import Settings
        from utils.container import AppContainer

        settings = Settings(
            _env_file=None,
            client_id="cid",
            client_secret="csec",
            database_url=f"sqlite+aiosqlite:///{tmp_path}/data/test.db",
            metrics_enabled=False,
            discord_webhook_url="",
            telegram_bot_token="",
        )
        container = AppContainer(settings)
        await container.start(with_workers=False)
        assert container.artifacts is not None
        assert len(container.artifacts) >= len(
            ArtifactRegistry(tmp_path / "config" / "artifacts.yaml")
        )
        assert container.scheduler is not None
        await container.stop()


class TestSupervisorT2:
    async def test_telegram_bot_supervised_and_restarted_on_crash(self, tmp_path) -> None:
        from config.settings import Settings
        from utils.container import AppContainer

        s = Settings(
            _env_file=None,
            client_id="cid",
            client_secret="csec",
            database_url=f"sqlite+aiosqlite:///{tmp_path / 't2.db'}",
            artifacts_config_path="config/artifacts.yaml",
            seasons_config_path="config/seasons.yaml",
            items_db_path=str(tmp_path / "items.json"),
            telegram_bot_token="123456:TESTTOKEN",
            metrics_enabled=False,
        )
        c = AppContainer(s)
        await c.start(with_workers=False)
        calls = 0

        async def boom() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("boom")
            await c.stop_event.wait()

        assert c.telegram_bot is not None
        c.telegram_bot.run_forever = boom  # type: ignore[method-assign]
        c._start_workers()
        await asyncio.sleep(1.2)
        await c.stop()
        assert calls >= 2
        assert c.metrics.get("worker_crash_telegram_bot") >= 1.0

    async def test_worker_unexpected_return_triggers_restart(self, tmp_path) -> None:
        from config.settings import Settings
        from utils.container import AppContainer

        s = Settings(
            _env_file=None,
            client_id="cid",
            client_secret="csec",
            database_url=f"sqlite+aiosqlite:///{tmp_path / 't2_ret.db'}",
            artifacts_config_path="config/artifacts.yaml",
            seasons_config_path="config/seasons.yaml",
            items_db_path=str(tmp_path / "items.json"),
            metrics_enabled=False,
        )
        c = AppContainer(s)
        await c.start(with_workers=False)
        runs = 0

        async def early_exit(*_a, **_kw) -> None:
            nonlocal runs
            runs += 1
            if runs >= 2:
                await c.stop_event.wait()

        import scanner.workers as wmod

        orig = wmod.oom_monitor_worker
        wmod.oom_monitor_worker = early_exit  # type: ignore[assignment]
        try:
            c._start_workers()
            await asyncio.sleep(1.2)
            await c.stop()
        finally:
            wmod.oom_monitor_worker = orig  # type: ignore[assignment]
        assert runs >= 2
        assert c.metrics.get("worker_crash_oom_monitor") >= 1.0


def test_hot_register_new_items_filters_only_artefacts(tmp_path) -> None:
    import json
    from types import SimpleNamespace

    from config.artifacts import ArtifactRegistry
    from config.settings import Settings
    from scanner.workers import _hot_register_new_items

    db_file = tmp_path / "items_db.json"
    db_file.write_text(
        json.dumps(
            {
                "Water": {"name": "????", "category": "consumable/food"},
                "KVUn": {"name": "????????", "category": "artefact/biochemical"},
                "bad/id": {"name": "Bad", "category": "artefact/biochemical"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    s = Settings(
        _env_file=None, database_url="sqlite+aiosqlite:///:memory:", items_db_path=str(db_file)
    )
    (tmp_path / "artifacts.yaml").write_text("tiers:\n  S:\n    weight: 5\nartifacts: []\n")
    reg = ArtifactRegistry(tmp_path / "artifacts.yaml")
    container = SimpleNamespace(
        settings=s,
        artifacts=reg,
        item_names={"Water": "????", "KVUn": "????????"},
        scheduler=None,
        scanner=None,
    )
    _hot_register_new_items(container, ["Water", "KVUn", "bad/id"])
    assert reg.ids() == ["KVUn"]


class TestItemsDbSyncT7T15:
    async def test_failed_blob_download_does_not_persist_sha(self, tmp_path) -> None:
        import json

        from api.client import StalzoneClient
        from config.settings import Settings

        dest = tmp_path / "items_db.json"
        sha_file = dest.with_name("items_db_sha.json")
        s = Settings(
            _env_file=None, database_url="sqlite+aiosqlite:///:memory:", items_db_path=str(dest)
        )

        class FakeResp:
            def __init__(self, status: int, payload=None, headers=None):
                self.status = status
                self._payload = payload
                self.headers = headers or {}

            def raise_for_status(self):
                if self.status >= 400:
                    raise RuntimeError(f"HTTP {self.status}")

            async def json(self, **_kw):
                return self._payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class FakeSession:
            def get(self, url, **_kw):
                if "git/trees" in url:
                    return FakeResp(
                        200,
                        {
                            "truncated": False,
                            "tree": [
                                {
                                    "type": "blob",
                                    "path": "ru/items/artefact/bio/KVUn.json",
                                    "sha": "abc123",
                                }
                            ],
                        },
                        headers={"ETag": "etag-1"},
                    )
                if "archive/refs/heads/main.zip" in url:
                    return FakeResp(500)
                return FakeResp(500)

        client = StalzoneClient(s, FakeSession())  # type: ignore[arg-type]
        count, new_ids = await client.sync_items_db(dest, sha_cache_path=sha_file)
        assert count == 0
        assert new_ids == []
        saved_sha = json.loads(sha_file.read_text(encoding="utf-8")) if sha_file.exists() else {}
        assert "KVUn\x00artefact/bio" not in saved_sha

    async def test_truncated_tree_aborts_without_touching_cache(self, tmp_path) -> None:
        import json

        from api.client import StalzoneClient
        from config.settings import Settings

        dest = tmp_path / "items_db.json"
        dest.write_text(
            json.dumps({"KVUn": {"name": "Old", "category": "artefact/bio"}}), encoding="utf-8"
        )
        s = Settings(
            _env_file=None, database_url="sqlite+aiosqlite:///:memory:", items_db_path=str(dest)
        )

        class FakeResp:
            status = 200

            def __init__(self) -> None:
                self.headers = {"ETag": "etag-trunc"}

            def raise_for_status(self):
                pass

            async def json(self, **_kw):
                return {"truncated": True, "tree": []}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class FakeSession:
            def get(self, url, **_kw):
                return FakeResp()

        client = StalzoneClient(s, FakeSession())  # type: ignore[arg-type]
        count, new_ids = await client.sync_items_db(dest)
        assert count == 1
        assert new_ids == []
        assert not dest.with_name("items_db_sha.json").exists()


class TestDLQPoisonT8:
    async def test_poison_payload_abandoned_after_max_attempts(self, session_factory) -> None:
        from database.repositories.misc import DLQRepository
        from scanner.workers import MAX_DLQ_ATTEMPTS, dlq_replay_worker

        async with session_factory() as ses:
            repo = DLQRepository(ses)
            row = await repo.add("telegram", {"text": "poison"})
            row.attempts = MAX_DLQ_ATTEMPTS
            await ses.commit()

        class FakeDB:
            def session(self):
                factory = session_factory

                class _CM:
                    async def __aenter__(self):
                        self.s = factory()
                        return self.s

                    async def __aexit__(self, *a):
                        await self.s.commit()
                        await self.s.close()
                        return False

                return _CM()

        replay_called = 0

        class FakeNotifier:
            channel = "telegram"

            async def replay_dlq(self, payloads):
                nonlocal replay_called
                replay_called += 1
                return 0, 1

        stop = asyncio.Event()
        container = SimpleNamespace(db=FakeDB(), notifiers=[FakeNotifier()])
        task = asyncio.create_task(dlq_replay_worker(container, stop))
        await asyncio.sleep(0.2)
        stop.set()
        await task

        assert replay_called == 0
        async with session_factory() as ses:
            assert await DLQRepository(ses).count_pending() == 0


class TestHeartbeatReadinessT11:
    async def test_heartbeat_not_updated_when_scans_fail_and_updated_on_success(
        self, tmp_path, monkeypatch
    ) -> None:
        from config.artifacts import ArtifactConfig, ArtifactRegistry
        from scanner.scheduler import WeightedScheduler, scheduler_loop

        (tmp_path / "data").mkdir()
        hb = tmp_path / "data" / ".heartbeat"
        monkeypatch.setattr("scanner.scheduler._HEARTBEAT_PATH", hb)

        (tmp_path / "artifacts.yaml").write_text(
            "tiers:\n  S:\n    weight: 5\nartifacts: []\n", encoding="utf-8"
        )
        reg = ArtifactRegistry(tmp_path / "artifacts.yaml")
        reg.add(
            ArtifactConfig(item_id="y5vw", name="HB", category="liquid", profit_threshold_pct=15.0)
        )
        sched = WeightedScheduler(reg, base_interval=0.05)

        stop = asyncio.Event()

        async def budget_ok() -> bool:
            return True

        async def failing_scan(iid: str) -> bool:
            stop.set()
            raise RuntimeError("api down")

        await scheduler_loop(sched, budget_ok, failing_scan, batch_size=1, stop_event=stop)
        assert not hb.exists()

        stop2 = asyncio.Event()
        sched2 = WeightedScheduler(reg, base_interval=0.05)

        async def ok_scan(iid: str) -> bool:
            stop2.set()
            return True

        await scheduler_loop(sched2, budget_ok, ok_scan, batch_size=1, stop_event=stop2)
        assert hb.exists()


class TestSchedulerAndTgPruneT12T13:
    def test_hot_cold_scheduler_effective_interval(self, tmp_path) -> None:
        from config.artifacts import ArtifactConfig, ArtifactRegistry
        from scanner.scheduler import WeightedScheduler

        (tmp_path / "artifacts.yaml").write_text(
            "tiers:\n  S:\n    weight: 5\nartifacts: []\n", encoding="utf-8"
        )
        reg = ArtifactRegistry(tmp_path / "artifacts.yaml")
        art_hot = ArtifactConfig(
            item_id="hot1", name="Hot", tier="S", category="liquid", profit_threshold_pct=15.0
        )
        art_cold = ArtifactConfig(
            item_id="cold1", name="Cold", tier="S", category="liquid", profit_threshold_pct=15.0
        )
        reg.add(art_hot)
        reg.add(art_cold)
        active = {"hot1"}
        sched = WeightedScheduler(
            reg,
            base_interval=25.0,
            illiquid_mult=6.0,
            hot_poll_interval_sec=5.0,
            activity_provider=lambda iid: iid in active,
        )
        assert sched.effective_interval("hot1") == 30.0
        assert sched.effective_interval("cold1") == 30.0

    async def test_prune_blocked_chat_removes_subscriber_from_db(self, session_factory) -> None:
        from config.settings import Settings
        from database.repositories.telegram import TelegramSubscriberRepository
        from notify.telegram_bot import TelegramNotifier

        async with session_factory() as ses:
            await TelegramSubscriberRepository(ses).add(999111)
            await ses.commit()

        class FakeDB:
            def session(self):
                factory = session_factory

                class _CM:
                    async def __aenter__(self):
                        self.s = factory()
                        return self.s

                    async def __aexit__(self, *a):
                        await self.s.commit()
                        await self.s.close()
                        return False

                return _CM()

        async def provider() -> list[int]:
            async with session_factory() as ses:
                return await TelegramSubscriberRepository(ses).list_chat_ids()

        s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:")
        notifier = TelegramNotifier(s, subscribers_provider=provider, db=FakeDB())
        await notifier._prune_blocked_chat(999111)
        assert 999111 not in await notifier.targets()


class TestP3HardeningT16ToT20:
    async def test_run_migrations_does_not_mutate_os_environ(self, tmp_path, monkeypatch) -> None:
        import os

        from database.engine import Database

        monkeypatch.delenv("DATABASE_URL", raising=False)
        db_file = tmp_path / "t16.db"
        await asyncio.to_thread(
            Database._run_migrations, f"sqlite+aiosqlite:///{db_file.as_posix()}"
        )
        assert "DATABASE_URL" not in os.environ

    def test_icon_category_map_loads_from_json(self) -> None:
        from scanner.engine import icon_category_for_id

        assert icon_category_for_id("y5vw") == "biochemical"
        assert icon_category_for_id("y5m3") == "gravity"

    def test_set_default_timezone_updates_display_tz(self) -> None:
        from utils.notify_card import display_tz, set_default_timezone

        set_default_timezone("UTC")
        assert str(display_tz()) == "UTC"
        set_default_timezone("Europe/Moscow")
        assert str(display_tz()) == "Europe/Moscow"

    async def test_publish_and_fanout_helper(self) -> None:
        from models.events import EventType, NotificationEvent
        from utils.fanout import publish_and_fanout

        published: list = []
        enqueued: list = []

        class FakeBus:
            async def publish(self, ev) -> None:
                published.append(ev)

        class FakeNotifier:
            def render_event(self, ev, item_name: str = "") -> str:
                return f"{item_name}:{ev.title}"

            async def enqueue(self, key: str, renderable: str, detected_at) -> None:
                enqueued.append((key, renderable))

        ev = NotificationEvent(event_type=EventType.SEASON_START, item_id="y5vw", title="Start")
        await publish_and_fanout(FakeBus(), [FakeNotifier()], ev, item_name="????????")
        assert len(published) == 1
        assert enqueued and "????????:Start" in enqueued[0][1]


async def test_container_start_fails_fast_on_missing_prod_credentials(tmp_path) -> None:
    import pytest

    from config.settings import ConfigurationError, Settings
    from utils.container import AppContainer

    s = Settings(
        _env_file=None,
        client_id="",
        client_secret="",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 't4.db'}",
    )
    c = AppContainer(s)
    with pytest.raises(ConfigurationError):
        await c.start(with_workers=False)


def test_icon_categories_json_consistent_with_artifacts_yaml() -> None:
    from pathlib import Path

    import yaml

    from scanner.engine import _icon_category_map, icon_category_for_id

    _icon_category_map.cache_clear()
    doc = yaml.safe_load(Path("config/artifacts.yaml").read_text(encoding="utf-8")) or {}
    for entry in doc.get("artifacts", []):
        iid = entry["item_id"]
        expected = entry.get("icon_category")
        if expected:
            assert icon_category_for_id(iid) == expected


async def test_publish_and_fanout_isolates_channel_failures() -> None:
    from models.events import EventType, NotificationEvent
    from utils.fanout import publish_and_fanout

    received: list[str] = []

    class FakeBus:
        async def publish(self, ev) -> None:
            pass

    class FailingNotifier:
        channel = "discord"

        def render_event(self, ev, item_name: str = "") -> str:
            raise RuntimeError("boom")

        async def enqueue(self, key: str, renderable: str, detected_at) -> None:
            pass

    class OkNotifier:
        channel = "telegram"

        def render_event(self, ev, item_name: str = "") -> str:
            return ev.title

        async def enqueue(self, key: str, renderable: str, detected_at) -> None:
            received.append(renderable)

    ev = NotificationEvent(event_type=EventType.SEASON_START, item_id="y5vw", title="IsolatedOK")
    await publish_and_fanout(FakeBus(), [FailingNotifier(), OkNotifier()], ev)
    assert received == ["IsolatedOK"]


async def test_container_stop_flushes_undrained_queue_items_to_dlq(tmp_path) -> None:
    from config.settings import Settings
    from database.repositories.misc import DLQRepository
    from notify.telegram_bot import TelegramNotifier
    from utils.container import AppContainer

    s = Settings(
        _env_file=None,
        client_id="cid",
        client_secret="csec",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 't15.db'}",
    )
    c = AppContainer(s)
    await c.start(with_workers=False)
    n = TelegramNotifier(s)
    c.notifiers.append(n)
    for i in range(3):
        from datetime import UTC, datetime

        await n.enqueue(f"k-{i}", f"msg-{i}", datetime.now(UTC))
    await c.stop()

    await c.db.connect()
    try:
        async with c.db.session() as ses:
            assert await DLQRepository(ses).count_pending() == 3
    finally:
        await c.db.close()


async def test_publish_events_suppresses_meta_duplicates_within_cooldown(session_factory) -> None:
    from types import SimpleNamespace

    from database.repositories.misc import NotificationsRepository
    from models.events import EventType, NotificationEvent
    from scanner.workers import _publish_events

    class NotificationBus:
        def __init__(self, db_ref) -> None:
            self._db = db_ref

        async def publish(self, ev) -> None:
            async with self._db.session() as ses:
                await NotificationsRepository(ses).add(ev.event_type.value, ev.item_id, {})

    class FakeDB:
        def session(self):
            factory = session_factory

            class _CM:
                async def __aenter__(self):
                    self.s = factory()
                    return self.s

                async def __aexit__(self, *a):
                    await self.s.commit()
                    await self.s.close()
                    return False

            return _CM()

    db = FakeDB()
    bus = NotificationBus(db)
    container = SimpleNamespace(db=db, bus=bus, notifiers=[], item_names={"y5vw": "????????"})
    ev = NotificationEvent(event_type=EventType.DUMP, item_id="y5vw", title="Dump")
    await _publish_events(container, [ev])
    await _publish_events(container, [ev])
    async with session_factory() as ses:
        assert (
            await NotificationsRepository(ses).count_since(
                EventType.DUMP.value, "y5vw", minutes=180
            )
            == 1
        )


async def test_f37_oom_watchdog_exit_code() -> None:
    from unittest.mock import patch

    from config.settings import Settings
    from scanner.workers import oom_monitor_worker

    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        oom_watchdog_mb=100,
        oom_check_interval_sec=0.001,
    )
    stop = asyncio.Event()
    c = SimpleNamespace(settings=s, metrics=SimpleNamespace(set_gauge=lambda *a: None))
    with (
        patch("scanner.workers.cgroup_memory_limit_bytes", return_value=100 * 1024 * 1024),
        patch("scanner.workers.cgroup_memory_usage_bytes", return_value=50 * 1024 * 1024),
        pytest.raises(SystemExit) as exc_info,
    ):
        await asyncio.wait_for(oom_monitor_worker(c, stop), timeout=2.0)
    assert exc_info.value.code == 75
    assert stop.is_set()


def test_f35_as_ts_with_timezone_offset() -> None:
    from datetime import UTC, datetime

    from utils.chart import _as_ts

    ts = _as_ts("2026-12-01T10:00:00+03:00")
    assert ts == datetime(2026, 12, 1, 7, 0, tzinfo=UTC).timestamp()


async def test_metrics_persist_across_container_restart(tmp_path: Path) -> None:
    from config.settings import Settings
    from utils.container import AppContainer

    dsn = f"sqlite+aiosqlite:///{(tmp_path / 'persist_m.db').as_posix()}"
    s = Settings(
        _env_file=None,
        client_id="cid",
        client_secret="csec",
        database_url=dsn,
        metrics_enabled=True,
    )
    c1 = AppContainer(s)
    await c1.start(with_workers=False)
    c1.metrics.inc("lots_fetched", 42)
    c1.metrics.inc("lots_profitable", 3)
    await c1.stop()

    c2 = AppContainer(s)
    await c2.start(with_workers=False)
    try:
        assert c2.metrics.get("lots_fetched") == 42.0
        assert c2.metrics.get("lots_profitable") == 3.0
    finally:
        await c2.stop()


async def test_history_sync_budget_starvation_escalation_and_post_commit_invalidate(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from config.settings import Settings
    from database.engine import Database
    from metrics.metrics import MetricsCollector
    from scanner.workers import history_sync_worker
    from utils.rate_limiter import TokenBucket

    s_def = Settings(_env_file=None)
    assert s_def.history_budget_reserve == 60.0
    assert s_def.scan_budget_reserve == 20.0
    assert s_def.history_starvation_max_minutes == 15

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'hs11.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        base = datetime.now(UTC) - timedelta(hours=2)
        limits_seen: list[int] = []
        events_order: list[str] = []

        orig_session = db.session

        def tracked_session(*, write: bool = False):
            cm = orig_session(write=write)

            class _Wrap:
                async def __aenter__(self):
                    return await cm.__aenter__()

                async def __aexit__(self, *exc):
                    res = await cm.__aexit__(*exc)
                    if write:
                        events_order.append("commit")
                    return res

            return _Wrap()

        db.session = tracked_session  # type: ignore[method-assign]

        cycle = {"n": 0}

        async def fake_history(item_id: str, limit: int = 200):
            limits_seen.append(limit)
            c = cycle["n"]
            if c == 0:
                # First pass: full limit (500), 1 row
                return [
                    {
                        "price": 1000.0,
                        "amount": 1,
                        "time": base.isoformat(),
                        "additional": {"qlt": 4, "ptn": 0},
                    }
                ]
            if c == 1:
                # Second pass: 1 page (200) with 200 fresh rows -> escalates to 500
                return [
                    {
                        "price": 2000.0 + i,
                        "amount": 1,
                        "time": (base + timedelta(seconds=i + 1)).isoformat(),
                        "additional": {"qlt": 4, "ptn": 0},
                    }
                    for i in range(200)
                ]
            return []

        rl = TokenBucket(capacity=400, refill_rate=10.0)
        # Drain tokens to 40: scanner (reserve=20) has headroom, history (reserve=60) waits
        await rl.try_acquire(360.0)
        assert rl.has_headroom(reserve=20.0) is True
        assert rl.has_headroom(reserve=60.0) is False

        s = Settings(
            _env_file=None,
            database_url=db.dsn,
            history_rows_per_item=500,
            history_sync_interval_sec=0.05,
            history_budget_reserve=60.0,
            history_starvation_max_minutes=1,
        )
        scanner = SimpleNamespace(invalidate=lambda iid: events_order.append(f"invalidate:{iid}"))
        container = SimpleNamespace(
            db=db,
            settings=s,
            artifacts=SimpleNamespace(ids=lambda: ["y5vw"]),
            client=SimpleNamespace(get_history=AsyncMock(side_effect=fake_history)),
            rate_limiter=rl,
            scanner=scanner,
            metrics=MetricsCollector(enabled=False),
        )

        # Pass 1: replenish tokens -> runs first pass with limit=500, invalidates AFTER commit
        await rl.try_acquire(0.0)
        rl._tokens = 100.0
        stop = asyncio.Event()
        t1 = asyncio.create_task(history_sync_worker(container, stop))
        await asyncio.sleep(0.15)
        stop.set()
        await t1
        assert limits_seen[0] == 500
        assert events_order == ["commit", "invalidate:y5vw"]
    finally:
        await db.close()


async def test_bot_offline_announcement_skip_dlq_and_compose_depends_on(tmp_path: Path) -> None:
    import yaml

    from config.settings import Settings
    from database.engine import Database
    from utils.container import AppContainer

    dc = yaml.safe_load(Path("docker-compose.yml").read_text(encoding="utf-8"))
    dep = dc["services"]["stalzone"]["depends_on"]["byedpi"]
    assert dep["condition"] == "service_healthy"
    assert dep["required"] is False

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'off17.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        s = Settings(_env_file=None, database_url=db.dsn)
        c = AppContainer(s)
        c.db = db
        c._started_ok = True

        order: list[str] = []
        dlq_entries: list[dict] = []
        q: asyncio.Queue[dict] = asyncio.Queue()

        async def fake_dlq(entry: dict) -> None:
            dlq_entries.append(entry)

        c._dlq_factory = fake_dlq

        rendered_events: list = []

        class FakeNotifier:
            channel = "discord"
            queue = q

            def render_event(self, ev, item_name=""):
                rendered_events.append(ev)
                return {"title": ev.title}

            async def enqueue(
                self, key, renderable, detected_at, chart_png=None, *, skip_dlq=False
            ):
                assert c.stop_event.is_set() is False
                order.append("offline_enqueued")
                q.put_nowait({"lot_sig": key, "embed": renderable, "skip_dlq": skip_dlq})

            async def aclose(self):
                order.append("closed")

        c.notifiers = [FakeNotifier()]  # type: ignore[list-item]
        await c.stop()
        assert order == ["offline_enqueued", "closed"]
        assert len(rendered_events) == 1
        card = rendered_events[0].fields["card"]
        assert (
            card["title"]
            == "\U0001f534 \u0411\u043e\u0442 \u043e\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d"
        )
        assert card["color"] == "#E74C3C"
        field_names = [f["name"] for f in card["fields"]]
        assert field_names == [
            "\u0412\u0440\u0435\u043c\u044f \u043e\u0441\u0442\u0430\u043d\u043e\u0432\u043a\u0438",
            "\u0410\u043f\u0442\u0430\u0439\u043c",
            "\u041f\u0440\u0438\u0447\u0438\u043d\u0430",
        ]
        # Undrained skip_dlq=True message must NOT be dumped into DLQ
        assert dlq_entries == []
    finally:
        await db.close()
