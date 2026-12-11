"""Scanner engine end-to-end with a fake API client."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from analytics.seasonality import SeasonEngine
from config.artifacts import ArtifactRegistry
from config.seasons import SeasonRegistry
from config.settings import Settings
from metrics.metrics import MetricsCollector
from models.events import EventType
from notify.feed import NotificationBus
from scanner.engine import AuctionScanner


class FakeClient:
    def __init__(self, lots):
        self._lots = lots

    async def get_lots(self, item_id, limit=200):
        return self._lots


class FakeDB:
    def __init__(self, session_factory):
        self.session_factory = session_factory

    def session(self):
        factory = self.session_factory

        class _CM:
            async def __aenter__(self):
                self.s = factory()
                return self.s

            async def __aexit__(self, *exc):
                if exc[0] is None:
                    await self.s.commit()
                else:
                    await self.s.rollback()
                await self.s.close()

        return _CM()


def make_settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        artifacts_config_path="config/artifacts.yaml",
        seasons_config_path="config/seasons.yaml",
        items_db_path="data/items_db.json",
        min_sample_size=3,
        min_profit_rub=0.0,
        min_lot_price_rub=0.0,
        chart_enabled=False,
    )


def make_scanner(settings, session_factory, lots, tmp_path, notifiers=None):
    artifacts = ArtifactRegistry(Path("config/artifacts.yaml"))
    seasons_registry = SeasonRegistry(Path("config/seasons.yaml"))
    seasons = SeasonEngine(seasons_registry)
    db = FakeDB(session_factory)
    bus = NotificationBus(db)
    metrics = MetricsCollector(enabled=False)
    scanner = AuctionScanner(
        settings=settings,
        db=db,
        client=FakeClient(lots),
        registry=artifacts,
        seasons=seasons,
        bus=bus,
        notifiers=notifiers or [],
        metrics=metrics,
        preseason_provider=None,
    )
    return scanner, bus, metrics


async def seed_history(
    session, item_id="y5vw", quality=5, upgrade=0, prices=None, rows_per_item=50
):
    from database.repositories.history import HistoryRepository

    repo = HistoryRepository(session, rows_per_item=rows_per_item)
    for p in prices or [1000, 1000, 1000, 1000, 1000]:
        await repo.add_sale(item_id, quality, upgrade, float(p))


class TestScannerEngine:
    async def test_profitable_lot_published(self, session, session_factory, tmp_path):
        settings = make_settings(tmp_path)
        await seed_history(session, prices=[1000] * 5)
        lots = [
            {
                "id": "lot1",
                "buyoutPrice": 300,
                "amount": 1,
                "additional": {"qlt": 5, "ptn": 0},
            }
        ]
        scanner, bus, metrics = make_scanner(settings, session_factory, lots, tmp_path)
        # exact artefact icon path from the synced items DB -> event carries it
        scanner.item_icons = {"y5vw": "global/icons/artefact/biochemical/y5vw.png"}
        received = []
        bus.subscribe(lambda e: received.append(e) or _noop())
        await scanner.scan_item("y5vw")
        await scanner.drain()
        assert any(e.event_type == EventType.LOT for e in received)
        assert metrics.get("lots_profitable") == 1
        lot_event = next(e for e in received if e.event_type == EventType.LOT)
        assert lot_event.fields["icon_url"] == (
            "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/"
            "main/global/icons/artefact/biochemical/y5vw.png"
        )
        # no stored icon path -> no amulet fallback, icon_url is None
        scanner.item_icons = {}
        await scanner.scan_item("y5vw")  # different price below avoids dedup? same price -> deduped
        assert all(
            e.fields.get("icon_url")
            != (
                "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/"
                "main/global/icons/amulet/y5vw.png"
            )
            for e in received
        )

    async def test_api_failure_tolerated(self, session_factory, tmp_path):
        settings = make_settings(tmp_path)
        scanner, _bus, metrics = make_scanner(settings, session_factory, [], tmp_path)
        scanner.client = SimpleNamespace(get_lots=AsyncMock(side_effect=RuntimeError("api down")))
        await scanner.scan_item("y5vw")  # must not raise
        assert metrics.get("lots_fetch_failed") == 1

    async def test_f33_market_lots_cleared_on_api_failure(self, session_factory, tmp_path):
        from scanner.providers import HistoryMetaProvider

        settings = make_settings(tmp_path)
        lots = [{"id": "l1", "buyoutPrice": 500, "amount": 1, "additional": {"qlt": 5, "ptn": 0}}]
        scanner, _bus, _m = make_scanner(settings, session_factory, lots, tmp_path)
        await scanner.scan_item("y5vw")
        await scanner.drain()
        assert len(scanner.market_lots["y5vw"]) == 1

        provider = HistoryMetaProvider(
            scanner.db,
            scanner.market_lots,
            market_lots_ts=scanner._market_lots_ts,
            max_age_sec=60.0,
        )
        assert provider.cheap_lots_count("y5vw", 5, 0, avg=1000.0, below_pct=25.0) == 1

        scanner.client = SimpleNamespace(get_lots=AsyncMock(side_effect=RuntimeError("api down")))
        # Fresh snapshot (< 600s) is preserved across transient API errors
        assert await scanner.scan_item("y5vw") is False
        assert len(scanner.market_lots["y5vw"]) == 1
        assert provider.cheap_lots_count("y5vw", 5, 0, avg=1000.0, below_pct=25.0) == 1
        # Once snapshot age exceeds 600s, transient error clears stale market_lots
        scanner._market_lots_ts["y5vw"] -= 601.0
        assert await scanner.scan_item("y5vw") is False
        assert scanner.market_lots["y5vw"] == []
        assert provider.cheap_lots_count("y5vw", 5, 0, avg=1000.0, below_pct=25.0) == 0

    async def test_untracked_item_skipped(self, session_factory, tmp_path):
        settings = make_settings(tmp_path)
        scanner, _bus, metrics = make_scanner(settings, session_factory, [], tmp_path)
        await scanner.scan_item("not-tracked")
        assert metrics.get("lots_fetched") == 0

    async def test_dedup_cooldown(self, session, session_factory, tmp_path):
        settings = make_settings(tmp_path)
        await seed_history(session, prices=[1000] * 5)
        lots = [
            {
                "id": "lot1",
                "buyoutPrice": 300,
                "amount": 1,
                "additional": {"qlt": 5, "ptn": 0},
            }
        ]
        scanner, bus, _m = make_scanner(settings, session_factory, lots, tmp_path)
        received = []
        bus.subscribe(lambda e: received.append(e) or _noop())
        await scanner.scan_item("y5vw")
        await scanner.drain()
        await scanner.scan_item("y5vw")  # same lot -> deduped
        assert len([e for e in received if e.event_type == EventType.LOT]) == 1

    async def test_market_snapshot_replaced(self, session, session_factory, tmp_path):
        settings = make_settings(tmp_path)
        lots = [
            {"id": "l1", "buyoutPrice": 900, "amount": 1, "additional": {"qlt": 5, "ptn": 0}},
            {"id": "l2", "buyoutPrice": 800, "amount": 1, "additional": {"qlt": 5, "ptn": 0}},
        ]
        scanner, _bus, _mm = make_scanner(settings, session_factory, lots, tmp_path)
        await scanner.scan_item("y5vw")
        await scanner.drain()
        from database.repositories.misc import MarketRepository

        repo = MarketRepository(session)
        assert await repo.get_price("y5vw", 5, 0) == 800.0

    async def test_event_carries_card_icon_and_db_count(self, session, session_factory, tmp_path):
        """Profitable-lot events expose icon_url / db_records_count / card payload."""
        settings = make_settings(tmp_path)
        await seed_history(session, prices=[1000] * 5)
        lots = [
            {
                "id": "lot-card",
                "buyoutPrice": 300,
                "amount": 1,
                "additional": {"qlt": 5, "ptn": 0},
            }
        ]
        scanner, bus, _m = make_scanner(settings, session_factory, lots, tmp_path)
        # exact artefact icon path from the synced items DB (no amulet guess)
        scanner.item_icons = {"y5vw": "global/icons/artefact/biochemical/y5vw.png"}
        received = []
        bus.subscribe(lambda e: received.append(e) or _noop())
        await scanner.scan_item("y5vw")
        await scanner.drain()
        event = next(e for e in received if e.event_type == EventType.LOT)
        assert event.fields["db_records_count"] == 5
        assert event.fields["has_chart"] is False  # chart_enabled=False in settings
        icon = event.fields["icon_url"]
        assert icon.startswith(
            "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/main/global/icons/"
        )
        assert icon.endswith("/global/icons/artefact/biochemical/y5vw.png")
        assert icon.endswith(".png")
        card = event.fields["card"]
        assert card["card"] is True
        assert card["title"] == "Выгодный лот обнаружен"
        names = [f["name"] for f in card["fields"]]
        assert names[:3] == ["Предмет", "Качество", "Цена выкупа"]
        assert card["footer"].startswith("Мониторинг аукциона • База: 5 шт. • ")

    async def test_resolve_icon_url_exact_path_no_amulet_fallback(self, session_factory, tmp_path):
        settings = make_settings(tmp_path)
        scanner, _b, _m = make_scanner(settings, session_factory, [], tmp_path)
        # local items DB icon path wins when present (normalised to EXBO raw form)
        scanner.item_icons = {"y5vw": "global/icons/artefact/biochemical/y5vw.png"}
        url = scanner.resolve_icon_url("y5vw", "amulet")
        assert url == (
            "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/"
            "main/global/icons/artefact/biochemical/y5vw.png"
        )
        # legacy stalzone.com absolute URL is rewritten to the canonical raw form
        scanner.item_icons = {"k3yv": "https://stalzone.com/items/icons/amulet/k3yv.png"}
        url2 = scanner.resolve_icon_url("k3yv", "amulet")
        assert url2.startswith(
            "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/main/global/icons/"
        )
        assert url2.endswith(".png")
        # no stored path -> direct raw URL built from the artefact's declared
        # sub-category (registry icon_category / curated id map), NOT a guessed
        # "amulet" folder and NOT None — icons resolve from millisecond zero.
        url3 = scanner.resolve_icon_url("abcd", "amulet")
        assert url3 == (
            "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/"
            "main/global/icons/artefact/other_arts/abcd.png"
        )

    async def test_resolve_icon_url_direct_from_registry_without_sync(
        self, session_factory, tmp_path
    ):
        """Regression: empty item_icons must still yield the exact raw URL.

        The artefact's declared ``icon_category`` (registry / curated map) is
        used from the first millisecond of the run — no items-db sync needed:
        ``y5vw`` + ``biochemical`` -> ``.../global/icons/artefact/biochemical/y5vw.png``.
        """
        settings = make_settings(tmp_path)
        scanner, _b, _m = make_scanner(settings, session_factory, [], tmp_path)
        scanner.item_icons = {}
        art = scanner.registry.get("y5vw")
        assert art is not None and art.icon_category == "biochemical"
        url = scanner.resolve_icon_url("y5vw")
        assert url == (
            "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/"
            "main/global/icons/artefact/biochemical/y5vw.png"
        )
        # case-insensitive registry lookup too
        assert scanner.resolve_icon_url("Y5VW") == url
        # electrophysical artefact resolves to its own folder as well
        url_em = scanner.resolve_icon_url("y5m3")
        assert url_em == (
            "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/"
            "main/global/icons/artefact/gravity/y5m3.png"
        )
        # generic 04yr-style id with an explicit biochemical category builds
        # the direct URL straight from the category argument semantics used
        # by artifact_icon_url: {category}/{item_id}.png
        from utils.notify_card import artifact_icon_url

        assert artifact_icon_url("04yr", "biochemical") == (
            "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/"
            "main/global/icons/artefact/biochemical/04yr.png"
        )

    async def test_batch_dedup_identical_lots_once(self, session, session_factory, tmp_path):
        """Anti-duplicate: two identical lots at 379 999 in ONE scan batch.

        Both lots share the same ``content_signature``; the signature must be
        registered in the dedup cache the moment the FIRST lot passes the
        filters (before it is queued), so the second copy never produces a
        duplicate LOT event within the same scan.
        """
        settings = make_settings(tmp_path)
        await seed_history(session, prices=[1_000_000.0] * 60)
        lots = [
            {
                "id": "dup-1",
                "buyoutPrice": 379_999,
                "amount": 1,
                "additional": {"qlt": 5, "ptn": 0},
            },
            {
                "id": "dup-2",
                "buyoutPrice": 379_999,
                "amount": 1,
                "additional": {"qlt": 5, "ptn": 0},
            },
            {
                "id": "comp-3",
                "buyoutPrice": 900_000,
                "amount": 1,
                "additional": {"qlt": 5, "ptn": 0},
            },
            # invalid ptn ("abc") must be dropped by Lot.from_api entirely —
            # never silently coerced to +0 (strict parse regression guard)
            {
                "id": "dup-bad",
                "buyoutPrice": 379_999,
                "amount": 1,
                "additional": {"qlt": 5, "ptn": "abc"},
            },
        ]
        from models.lot import Lot as _Lot

        lot_a, lot_b = (_Lot.from_api("y5vw", p) for p in lots[:2])
        assert lot_a.content_signature == lot_b.content_signature
        with pytest.raises(ValueError):
            _Lot.from_api("y5vw", lots[-1])
        from scanner.filters import ProfitFilter as _PF

        scanner, bus, metrics = make_scanner(settings, session_factory, lots, tmp_path)
        scanner.filters = [f for f in scanner.filters if not isinstance(f, _PF)]
        received: list = []
        bus.subscribe(lambda e: received.append(e) or _noop())
        await scanner.scan_item("y5vw")
        await scanner.drain()
        lot_events = [e for e in received if e.event_type == EventType.LOT]
        # only the FIRST identical lot is published — no in-batch duplicate
        assert len(lot_events) == 1
        assert metrics.get("lots_profitable") == 1

    async def test_resolve_icon_url_case_insensitive(self, session_factory, tmp_path):
        """Live bug: Stalzone API ids like ``Y5VW`` vs repo file ``y5vw.png``.

        resolve_icon_url must find the stored lowercase icon path regardless
        of the id casing supplied by the scanner and never fall back to a
        guessed ``amulet`` folder.
        """
        settings = make_settings(tmp_path)
        scanner, _b, _m = make_scanner(settings, session_factory, [], tmp_path)
        scanner.item_icons = {"y5vw": "global/icons/artefact/biochemical/y5vw.png"}
        url = scanner.resolve_icon_url("Y5VW", "amulet")
        assert url == (
            "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/"
            "main/global/icons/artefact/biochemical/y5vw.png"
        )
        # mirrored uppercase key resolves too
        scanner.item_icons = {"Y5VW": "global/icons/artefact/biochemical/y5vw.png"}
        assert scanner.resolve_icon_url("y5vw") == url

    async def test_chart_rule_gt_30_records(self, session, session_factory, tmp_path):
        """Chart renders only when the DB tier history has strictly more than 30 rows."""
        from notify.base import BaseNotifier

        class CapturingNotifier(BaseNotifier):
            channel = "capture"

            def __init__(self):
                self.captured: list = []

            def render_event(self, event, item_name=""):
                return {"title": event.title}

            async def enqueue(self, key, renderable, detected_at, chart_png=None):
                self.captured.append(chart_png)

            async def run_sender(self, stop):
                pass

            async def replay_dlq(self, payloads):
                return (0, 0)

        def make_lots(tag: str, price: float):
            return [
                {
                    "id": f"lot-chart-{tag}",
                    # y5vw is Tier D (illiquid) with profit_threshold_pct=50: the
                    # lot must be cheap enough (300/290 vs avg 1000 -> >200%) to
                    # pass ProfitFilter. The second run uses a different price so
                    # the content-signature dedup ((item_id, quality, upgrade,
                    # round(price))) does not suppress the repeat notification.
                    "buyoutPrice": price,
                    "amount": 1,
                    "additional": {"qlt": 5, "ptn": 0},
                }
            ]

        async def run_scan(count: int, price: float):
            settings = make_settings(tmp_path)
            settings.chart_enabled = True
            # rows_per_item must exceed the seeded count, otherwise the
            # ring-buffer cap prunes history below the >30 chart threshold.
            await seed_history(session, prices=[1000.0] * count, rows_per_item=max(50, count + 10))
            notifier = CapturingNotifier()
            scanner, _bus, _m = make_scanner(
                settings,
                session_factory,
                make_lots(str(count), price),
                tmp_path,
                notifiers=[notifier],
            )
            render_calls: list = []

            async def fake_render(lot, item_name=""):
                render_calls.append((item_name, lot.quality, lot.upgrade))
                return b"PNGDATA"

            scanner._render_chart = fake_render  # type: ignore[method-assign]
            await scanner.scan_item("y5vw")
            await scanner.drain()
            return notifier, render_calls

        # exactly 30 records -> NO chart (rule is strict > 30)
        notifier30, calls30 = await run_scan(30, price=300)
        assert calls30 == []
        assert notifier30.captured == [None]

        # 31 records -> chart attached with a human title + rarity colour path.
        # Different price than the first run so content-signature dedup allows
        # the second notification through.
        notifier31, calls31 = await run_scan(31, price=290)
        assert len(calls31) == 1
        assert notifier31.captured == [b"PNGDATA"]

    def test_chart_title_is_human_readable(self, session_factory, tmp_path):
        settings = make_settings(tmp_path)
        scanner, _b, _m = make_scanner(settings, session_factory, [], tmp_path)
        title = scanner.chart_title("Кристалл Изнанки", 4, 15)
        assert title == "Кристалл Изнанки • Исключительный (+15)"
        assert scanner.chart_title("", 2, 0) == "? • Особый (+0)"


async def _noop():
    return None


class TestClaimReleaseT5:
    async def test_render_chart_failure_releases_claim_for_next_scan(
        self, session, session_factory, tmp_path
    ) -> None:
        settings = make_settings(tmp_path)
        settings.chart_enabled = True
        await seed_history(session, prices=[1_000_000.0] * 35)
        lots = [
            {
                "id": "lot-t5",
                "buyoutPrice": 500_000,
                "amount": 1,
                "additional": {"qlt": 5, "ptn": 0},
            }
        ]
        scanner, bus, _ = make_scanner(settings, session_factory, lots, tmp_path)
        received: list = []
        bus.subscribe(lambda e: received.append(e) or _noop())

        async def boom_chart(*_a, **_kw):
            raise RuntimeError("chart boom")

        scanner._render_chart = boom_chart  # type: ignore[method-assign]
        await scanner.scan_item("y5vw")
        await scanner.drain()
        assert received == []

        async def ok_chart(*_a, **_kw):
            return None

        scanner._render_chart = ok_chart  # type: ignore[method-assign]
        await scanner.scan_item("y5vw")
        await scanner.drain()
        assert len(received) == 1

    async def test_enqueue_queue_full_releases_claim(
        self, session, session_factory, tmp_path
    ) -> None:
        settings = make_settings(tmp_path)
        await seed_history(session, prices=[1_000_000.0] * 15)
        lots = [
            {
                "id": "lot-qfull",
                "buyoutPrice": 500_000,
                "amount": 1,
                "additional": {"qlt": 5, "ptn": 0},
            }
        ]
        scanner, _bus, _ = make_scanner(settings, session_factory, lots, tmp_path)

        class FullNotifier:
            channel = "telegram"

            def render_event(self, ev, item_name=""):
                return "msg"

            async def enqueue(self, *_a, **_kw):
                raise asyncio.QueueFull()

        scanner.notifiers = [FullNotifier()]
        await scanner.scan_item("y5vw")
        await scanner.drain()

        sent: list[str] = []

        class OkNotifier:
            channel = "telegram"

            def render_event(self, ev, item_name=""):
                return "msg"

            async def enqueue(self, key, *_a, **_kw):
                sent.append(key)

        scanner.notifiers = [OkNotifier()]
        await scanner.scan_item("y5vw")
        await scanner.drain()
        # When ALL notifiers fail to enqueue, claim is released so next scan can retry
        assert len(sent) == 1


async def test_permanent_api_error_negative_cache_and_registry_evict(
    session_factory, tmp_path: Path
) -> None:
    from api.client import PermanentApiError
    from config.artifacts import ArtifactConfig

    settings = make_settings(tmp_path)
    scanner, _bus, metrics = make_scanner(settings, session_factory, [], tmp_path)
    dyn_path = tmp_path / "dynamic_artifacts.json"
    scanner.settings = settings.model_copy(update={"dynamic_artifacts_path": str(dyn_path)})

    # Static YAML item is NOT removed by evict(), enters negative cache (1h)
    assert scanner.registry.evict("y5vw", dump_path=dyn_path) is False
    scanner.client = SimpleNamespace(
        get_lots=AsyncMock(side_effect=PermanentApiError("HTTP 404: /RU/auction/y5vw/lots"))
    )
    assert await scanner.scan_item("y5vw") is False
    assert metrics.get("lots_fetch_failed") == 1
    assert scanner._perm_error_streak["y5vw"] == 1
    assert "y5vw" in scanner._negative_cache_until

    # Second scan during negative cache window skips API call immediately
    assert await scanner.scan_item("y5vw") is False
    assert metrics.get("lots_fetch_failed") == 1

    # Simulate expiry of negative cache -> second PermanentApiError doubles backoff (2h)
    scanner._negative_cache_until["y5vw"] = 0.0
    assert await scanner.scan_item("y5vw") is False
    assert scanner._perm_error_streak["y5vw"] == 2

    # Successful scan clears negative cache and streak
    scanner._negative_cache_until["y5vw"] = 0.0
    scanner.client = SimpleNamespace(get_lots=AsyncMock(return_value=[]))
    assert await scanner.scan_item("y5vw") is True
    assert "y5vw" not in scanner._perm_error_streak
    assert "y5vw" not in scanner._negative_cache_until

    # Dynamic item IS removed by evict() and persisted to dynamic_artifacts.json
    dyn_art = ArtifactConfig(item_id="dyn99", name="Dyn", tier="D")
    assert scanner.registry.add(dyn_art) is True
    scanner.registry.dump_dynamic(dyn_path)
    scanner.client = SimpleNamespace(
        get_lots=AsyncMock(side_effect=PermanentApiError("HTTP 404: /RU/auction/dyn99/lots"))
    )
    assert await scanner.scan_item("dyn99") is False
    assert scanner.registry.get("dyn99") is None


async def test_lots_truncation_next_page_and_fresh_48h_fast_track(
    session, session_factory, tmp_path: Path
) -> None:
    from datetime import UTC, datetime, timedelta

    from api.client import LotsPage, StalzoneClient
    from config.settings import Settings
    from metrics.metrics import MetricsCollector
    from scanner.scheduler import WeightedScheduler
    from scanner.workers import fresh_lots_worker
    from utils.rate_limiter import TokenBucket

    # 1. Client LotsPage + truncation metric + offset=200 next page fetch
    calls: list[dict] = []

    class FakeResp:
        status = 200

        def __init__(self, body):
            self._body = body
            self.headers: dict[str, str] = {}

        def raise_for_status(self):
            pass

        async def json(self, **_kw):
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeSess:
        def get(self, url, params=None, **_kw):
            calls.append(dict(params or {}))
            if (params or {}).get("offset") == 200:
                return FakeResp(
                    {
                        "total": 201,
                        "lots": [
                            {
                                "id": "p2-1",
                                "buyoutPrice": 600_000,
                                "amount": 1,
                                "additional": {"qlt": 3, "ptn": 0},
                            }
                        ],
                    }
                )
            page1_lots = [
                {
                    "id": f"p1-{i}",
                    "buyoutPrice": 500_000 + i,
                    "amount": 1,
                    "additional": {"qlt": 2, "ptn": 0},
                }
                for i in range(200)
            ]
            return FakeResp({"total": 201, "lots": page1_lots})

    s = make_settings(tmp_path)
    metrics = MetricsCollector(enabled=False)
    rl = TokenBucket(capacity=400, refill_rate=10.0)
    cli = StalzoneClient(s, FakeSess(), rate_limiter=rl, metrics=metrics)  # type: ignore[arg-type]
    scanner, bus, _ = make_scanner(s, session_factory, [], tmp_path)
    scanner.client = cli
    scanner.metrics = metrics
    await scanner.scan_item("wglp")
    assert metrics.get("lots_truncated") == 1.0
    assert metrics.get("lots_next_page_fetched") == 1.0
    assert len(scanner.market_lots["wglp"]) == 201
    assert any(c.get("offset") == 200 for c in calls)

    # 2. Budget deduction for fresh_48h_budget_rps
    s_base = Settings(_env_file=None, fresh_48h_enabled=False, fresh_48h_budget_rps=1.2)
    s_fast = Settings(_env_file=None, fresh_48h_enabled=True, fresh_48h_budget_rps=1.2)
    sched_base = WeightedScheduler(scanner.registry, base_interval=15.0, settings=s_base)
    sched_fast = WeightedScheduler(scanner.registry, base_interval=15.0, settings=s_fast)
    assert sched_base.budget_rps() - sched_fast.budget_rps() == pytest.approx(1.2)

    # 3. fresh_lots_worker detects fresh 48h lot, ignores old 48h / 24h lots, and deduplicates
    await seed_history(session, item_id="wglp", quality=3, upgrade=0, prices=[1_000_000.0] * 10)
    now = datetime.now(UTC)
    fresh_payload = [
        # Fresh 48h profitable lot -> passes
        {
            "id": "fresh-48-ok",
            "buyoutPrice": 500_000,
            "amount": 1,
            "startTime": (now - timedelta(seconds=30)).isoformat(),
            "endTime": (now - timedelta(seconds=30) + timedelta(hours=48)).isoformat(),
            "additional": {"qlt": 3, "ptn": 0},
        },
        # Old 48h lot (> max_age) -> ignored
        {
            "id": "old-48",
            "buyoutPrice": 400_000,
            "amount": 1,
            "startTime": (now - timedelta(minutes=20)).isoformat(),
            "endTime": (now - timedelta(minutes=20) + timedelta(hours=48)).isoformat(),
            "additional": {"qlt": 3, "ptn": 0},
        },
        # Fresh 24h lot (not 48h) -> ignored by fast-track
        {
            "id": "fresh-24",
            "buyoutPrice": 400_000,
            "amount": 1,
            "startTime": (now - timedelta(seconds=10)).isoformat(),
            "endTime": (now - timedelta(seconds=10) + timedelta(hours=24)).isoformat(),
            "additional": {"qlt": 3, "ptn": 0},
        },
    ]

    class FreshClient:
        def __init__(self) -> None:
            self.sort_seen: list[tuple[str, str]] = []

        async def get_lots(
            self,
            item_id: str,
            limit: int = 200,
            *,
            offset: int = 0,
            sort: str = "buyout_price",
            order: str = "asc",
        ):
            self.sort_seen.append((sort, order))
            if item_id == "wglp" and sort == "time_created":
                return LotsPage(lots=fresh_payload, total=3)
            return LotsPage(lots=[], total=0)

    f_cli = FreshClient()
    scanner.client = f_cli  # type: ignore[assignment]
    scanner.market_group["wglp"] = {(3, 0): [900_000.0]}
    received: list = []
    bus.subscribe(lambda ev: received.append(ev) or _noop())

    s_w = s.model_copy(
        update={
            "allowed_tiers": "S",
            "fresh_48h_enabled": True,
            "fresh_48h_tiers": "S",
            "fresh_48h_interval_sec": 0.05,
            "fresh_48h_max_age_sec": 300,
        }
    )
    scanner.settings = s_w
    container = SimpleNamespace(
        settings=s_w,
        artifacts=scanner.registry,
        scanner=scanner,
        client=f_cli,
        seasons=scanner.seasons,
        rate_limiter=rl,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(fresh_lots_worker(container, stop))
    await asyncio.sleep(0.18)
    stop.set()
    await task

    assert ("time_created", "desc") in f_cli.sort_seen
    assert metrics.get("fresh_48h_lots_found") == 1.0
    assert len(received) == 1
    assert "Новый лот (48ч)" in received[0].title


async def test_nonstandard_duration_kept_and_detection_age_observed(
    session, session_factory, tmp_path: Path
) -> None:
    from datetime import UTC, datetime, timedelta

    from metrics.metrics import MetricsCollector

    settings = make_settings(tmp_path)
    await seed_history(session, prices=[1_000_000.0] * 10)
    await session.commit()
    now = datetime.now(UTC)
    lots = [
        {
            "id": "nonstd-1",
            "buyoutPrice": 300_000,
            "amount": 1,
            "startTime": (now - timedelta(seconds=25)).isoformat(),
            "endTime": (now - timedelta(seconds=25) + timedelta(hours=5)).isoformat(),
            "additional": {"qlt": 5, "ptn": 0},
        },
        {
            "id": "nonstd-2",
            "buyoutPrice": 900_000,
            "amount": 1,
            "startTime": (now - timedelta(seconds=20)).isoformat(),
            "endTime": (now - timedelta(seconds=20) + timedelta(hours=7)).isoformat(),
            "additional": {"qlt": 5, "ptn": 0},
        },
    ]
    scanner, _bus, _ = make_scanner(settings, session_factory, lots, tmp_path)
    m = MetricsCollector(enabled=True)
    scanner.metrics = m
    assert await scanner.scan_item("y5vw") is True
    await scanner.drain()
    assert len(scanner.market_lots["y5vw"]) == 2
    assert m.get("lot_invalid_duration") == 2.0
    assert m.get("lot_age_at_detection_seconds") >= 20.0


async def test_post_publish_failure_keeps_claim_and_nonblocking_chart(
    session, session_factory, tmp_path: Path
) -> None:
    import time

    settings = make_settings(tmp_path)
    settings.chart_enabled = True
    await seed_history(session, prices=[1_000_000.0] * 35)
    await session.commit()
    lots = [
        {
            "id": "lot-postpub",
            "buyoutPrice": 400_000,
            "amount": 1,
            "additional": {"qlt": 5, "ptn": 0},
        }
    ]
    scanner, bus, _ = make_scanner(settings, session_factory, lots, tmp_path)

    async def slow_chart(*_a, **_kw):
        await asyncio.sleep(0.25)
        return None

    class BoomNotifier:
        channel = "discord"

        def render_event(self, ev, item_name=""):
            return {"title": ev.title}

        async def enqueue(self, *_a, **_kw):
            raise RuntimeError("enqueue boom after publish")

    scanner._render_chart = slow_chart  # type: ignore[method-assign]
    scanner.notifiers = [BoomNotifier()]  # type: ignore[list-item]

    t0 = time.monotonic()
    assert await scanner.scan_item("y5vw") is True
    # scan_item returns immediately without waiting 0.25s for chart rendering
    assert (time.monotonic() - t0) < 0.20
    await scanner.drain()

    # Single failing notifier (delivered_any=False) releases claim so next scan retries
    received: list = []
    bus.subscribe(lambda ev: received.append(ev) or _noop())
    assert await scanner.scan_item("y5vw") is True
    await scanner.drain()
    assert len(received) == 1


async def test_price_cache_ttl_generation_race_and_immutable_context(
    session, session_factory, tmp_path: Path
) -> None:
    from types import MappingProxyType

    from database.repositories.history import HistoryRepository
    from scanner.engine import PRICE_CACHE_TTL_SEC

    settings = make_settings(tmp_path)
    await seed_history(session, prices=[1_000_000.0] * 10)
    await session.commit()

    lots = [
        {
            "id": "cache-lot-1",
            "buyoutPrice": 400_000,
            "amount": 1,
            "additional": {"qlt": 5, "ptn": 0},
        }
    ]
    scanner, _bus, _ = make_scanner(settings, session_factory, lots, tmp_path)

    captured_ctx: list = []

    class SpyFilter:
        def check(self, lot, ctx) -> bool:
            captured_ctx.append(ctx)
            return False

    scanner.filters = [SpyFilter()]  # type: ignore[list-item]

    # 1. First scan populates _price_cache and exposes MappingProxyType in ScanContext
    assert await scanner.scan_item("y5vw") is True
    assert "y5vw" in scanner._price_cache
    assert isinstance(captured_ctx[0].avg_cache, MappingProxyType)
    assert isinstance(captured_ctx[0].samples, MappingProxyType)
    with pytest.raises(TypeError):
        captured_ctx[0].avg_cache[(5, 0)] = 1.0  # type: ignore[index]

    # 2. Within TTL (120s), cached average is reused even if DB changes
    async with session_factory() as s2:
        repo = HistoryRepository(s2)
        for _ in range(15):
            await repo.add_sale("y5vw", 5, 0, 2_000_000.0)
        await s2.commit()

    await scanner.scan_item("y5vw")
    assert captured_ctx[1].avg_cache[(5, 0)] == pytest.approx(1_000_000.0)

    # 3. After TTL expires (> 120s), DB is re-read
    avg_d, samp_d, ts_old, gen_old = scanner._price_cache["y5vw"]
    scanner._price_cache["y5vw"] = (avg_d, samp_d, ts_old - PRICE_CACHE_TTL_SEC - 1.0, gen_old)
    await scanner.scan_item("y5vw")
    assert captured_ctx[2].avg_cache[(5, 0)] > 1_400_000.0

    # 4. Concurrent invalidate() during DB read must NOT write stale entry into _price_cache
    scanner.invalidate("y5vw")
    orig_get_cache = HistoryRepository.get_price_cache

    async def slow_get_cache(self, item_id: str, *a, **kw):
        res = await orig_get_cache(self, item_id, *a, **kw)
        scanner.invalidate(item_id)
        return res

    HistoryRepository.get_price_cache = slow_get_cache  # type: ignore[method-assign]
    try:
        await scanner.scan_item("y5vw")
        assert "y5vw" not in scanner._price_cache
    finally:
        HistoryRepository.get_price_cache = orig_get_cache  # type: ignore[method-assign]


async def test_evaluate_fresh_lots_respects_invalidated_on_seasonal_item(
    session, session_factory, tmp_path: Path
) -> None:
    from datetime import UTC, datetime, timedelta

    from database.repositories.misc import MetaStateRepository

    settings = make_settings(tmp_path)
    await seed_history(session, item_id="rn1z", quality=4, upgrade=0, prices=[1_000_000.0] * 10)
    await MetaStateRepository(session).set("invalid:rn1z:4:0", "1000000")
    await session.commit()

    scanner, bus, _ = make_scanner(settings, session_factory, [], tmp_path)
    scanner.market_group["rn1z"] = {(4, 0): [900_000.0]}
    received: list = []
    bus.subscribe(lambda ev: received.append(ev) or _noop())

    now = datetime.now(UTC)
    raw = [
        {
            "id": "fresh-seasonal-nerfed",
            "buyoutPrice": 400_000,
            "amount": 1,
            "startTime": (now - timedelta(seconds=20)).isoformat(),
            "endTime": (now - timedelta(seconds=20) + timedelta(hours=48)).isoformat(),
            "additional": {"qlt": 4, "ptn": 0},
        }
    ]
    found = await scanner.evaluate_fresh_lots("rn1z", raw)
    await scanner.drain()
    assert found == 0
    assert received == []


async def test_partial_notifier_failure_isolates_channels_and_keeps_claim(
    session, session_factory, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path)
    await seed_history(session, prices=[1_000_000.0] * 15)
    await session.commit()
    lots = [
        {
            "id": "lot-partial-ch",
            "buyoutPrice": 400_000,
            "amount": 1,
            "additional": {"qlt": 5, "ptn": 0},
        }
    ]
    scanner, _bus, _ = make_scanner(settings, session_factory, lots, tmp_path)

    class BoomNotifier:
        channel = "discord"

        def render_event(self, ev, item_name=""):
            return {"title": ev.title}

        async def enqueue(self, *_a, **_kw):
            raise RuntimeError("discord queue boom")

    delivered: list[str] = []

    class OkNotifier:
        channel = "telegram"

        def render_event(self, ev, item_name=""):
            return "msg"

        async def enqueue(self, key, *_a, **_kw):
            delivered.append(key)

    scanner.notifiers = [BoomNotifier(), OkNotifier()]  # type: ignore[list-item]
    assert await scanner.scan_item("y5vw") is True
    await scanner.drain()
    assert len(delivered) == 1

    # Because telegram succeeded, claim stays intact on next scan
    assert await scanner.scan_item("y5vw") is True
    await scanner.drain()
    assert len(delivered) == 1


async def test_evaluate_fresh_lots_respects_nerfed_at(
    session, session_factory, tmp_path: Path
) -> None:
    from datetime import UTC, datetime, timedelta

    from config.artifacts import ArtifactConfig

    settings = make_settings(tmp_path)
    now = datetime.now(UTC)
    nerf_time = now - timedelta(hours=1)
    from database.repositories.history import HistoryRepository

    repo = HistoryRepository(session)
    for i in range(10):
        await repo.add_sale(
            "wglp", 3, 0, 1_000_000.0, created_at=nerf_time - timedelta(hours=2, minutes=i)
        )
    await session.commit()

    scanner, bus, _ = make_scanner(settings, session_factory, [], tmp_path)
    scanner.registry._by_id["wglp"] = ArtifactConfig(
        item_id="wglp", name="Kalina", tier="S", min_quality=2, nerfed_at=nerf_time
    )
    received: list = []
    bus.subscribe(lambda ev: received.append(ev) or _noop())

    raw = [
        {
            "id": "fresh-nerfed-item",
            "buyoutPrice": 400_000,
            "amount": 1,
            "startTime": (now - timedelta(seconds=20)).isoformat(),
            "endTime": (now - timedelta(seconds=20) + timedelta(hours=48)).isoformat(),
            "additional": {"qlt": 3, "ptn": 0},
        }
    ]
    found = await scanner.evaluate_fresh_lots("wglp", raw)
    await scanner.drain()
    assert found == 0
    assert received == []


async def test_fresh_lots_worker_does_not_mark_seen_on_eval_failure(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from scanner.workers import fresh_lots_worker

    settings = make_settings(tmp_path)
    settings.fresh_48h_interval_sec = 0.05
    now = datetime.now(UTC)
    raw_lot = {
        "id": "fresh-retry-lot",
        "buyoutPrice": 350_000,
        "amount": 1,
        "startTime": (now - timedelta(seconds=10)).isoformat(),
        "endTime": (now - timedelta(seconds=10) + timedelta(hours=48)).isoformat(),
        "additional": {"qlt": 5, "ptn": 0},
    }

    class FakeClient:
        async def get_lots(self, *_a, **_kw):
            return [raw_lot]

    calls = 0

    class FlakyScanner:
        async def evaluate_fresh_lots(self, _item_id: str, lots: list) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient db lock")
            return len(lots)

    art = SimpleNamespace(item_id="y5vw", tier="S")
    container = SimpleNamespace(
        settings=settings,
        artifacts=SimpleNamespace(all=lambda: [art]),
        scanner=FlakyScanner(),
        client=FakeClient(),
        seasons=None,
        rate_limiter=None,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(fresh_lots_worker(container, stop))
    await asyncio.sleep(0.65)
    stop.set()
    await task
    assert calls >= 2


async def test_dlq_replay_worker_drops_expired_lot(session_factory, tmp_path: Path) -> None:
    import json
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from database.repositories.misc import DLQRepository
    from metrics.metrics import MetricsCollector
    from scanner.workers import dlq_replay_worker

    settings = make_settings(tmp_path)
    expired_at = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    async with session_factory() as s:
        repo = DLQRepository(s)
        await repo.add(
            channel="telegram",
            payload={"key": "sig-exp", "renderable": json.dumps({"end_time": expired_at})},
        )
        await s.commit()

    replayed: list = []

    class DummyNotifier:
        channel = "telegram"

        async def replay_dlq(self, payloads):
            replayed.extend(payloads)
            return len(payloads), 0

    metrics = MetricsCollector(enabled=True)
    db_wrap = SimpleNamespace(session=session_factory)
    container = SimpleNamespace(
        settings=settings,
        metrics=metrics,
        notifiers=[DummyNotifier()],
        db=db_wrap,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(dlq_replay_worker(container, stop))
    await asyncio.sleep(0.15)
    stop.set()
    await task

    assert replayed == []
    assert metrics.get("dlq_expired_dropped") == 1.0


async def test_filter_rejections_increment_metrics_and_log(
    session, session_factory, tmp_path: Path, capsys
) -> None:
    from metrics.metrics import MetricsCollector

    settings = make_settings(tmp_path)
    await seed_history(session, prices=[1_000_000.0] * 15)
    await session.commit()
    lots = [
        {
            "id": "lot-expensive",
            "buyoutPrice": 990_000,
            "amount": 1,
            "additional": {"qlt": 5, "ptn": 0},
        }
    ]
    scanner, _bus, _ = make_scanner(settings, session_factory, lots, tmp_path)
    m = MetricsCollector(enabled=True)
    scanner.metrics = m
    assert await scanner.scan_item("y5vw") is True
    assert m.get("filter_rejected_profitfilter") == 1.0
    out = capsys.readouterr().out
    assert "scan_filter_rejections" in out
    assert "ProfitFilter" in out


async def test_dlq_replay_worker_drops_stale_lot_by_detected_at(
    session_factory, tmp_path: Path, capsys
) -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from database.repositories.misc import DLQRepository
    from metrics.metrics import MetricsCollector
    from scanner.workers import dlq_replay_worker

    settings = make_settings(tmp_path)
    settings.dlq_max_age_min = 30.0
    stale_det = (datetime.now(UTC) - timedelta(minutes=45)).isoformat()
    async with session_factory() as s:
        repo = DLQRepository(s)
        await repo.add(
            channel="discord",
            payload={"lot_sig": "sig-stale", "detected_at": stale_det, "embed": {"title": "Old"}},
        )
        await s.commit()

    replayed: list = []

    class DummyNotifier:
        channel = "discord"

        async def replay_dlq(self, payloads):
            replayed.extend(payloads)
            return len(payloads), 0

    metrics = MetricsCollector(enabled=True)
    container = SimpleNamespace(
        settings=settings,
        metrics=metrics,
        notifiers=[DummyNotifier()],
        db=SimpleNamespace(session=session_factory),
    )
    stop = asyncio.Event()
    task = asyncio.create_task(dlq_replay_worker(container, stop))
    await asyncio.sleep(0.15)
    stop.set()
    await task

    assert replayed == []
    assert metrics.get("dlq_expired_dropped") == 1.0
    assert "dlq_stale_lot_dropped" in capsys.readouterr().out


async def test_dispatch_profitable_logs_exception_and_releases_claim(
    session, session_factory, tmp_path: Path, capsys
) -> None:
    from database.repositories.misc import SentLotsRepository

    settings = make_settings(tmp_path)
    await seed_history(session, prices=[1_000_000.0] * 15)
    await session.commit()
    lots = [
        {
            "id": "lot-disp-err",
            "buyoutPrice": 400_000,
            "amount": 1,
            "additional": {"qlt": 5, "ptn": 0},
        }
    ]
    scanner, bus, _ = make_scanner(settings, session_factory, lots, tmp_path)

    async def broken_publish(_event) -> None:
        raise RuntimeError("bus_publish_boom")

    bus.publish = broken_publish  # type: ignore[method-assign]
    assert await scanner.scan_item("y5vw") is True
    await scanner.drain()

    out = capsys.readouterr().out
    assert "dispatch_profitable_failed" in out
    async with session_factory() as check_s:
        claimed = await SentLotsRepository(check_s, cooldown_min=30).sent_set(
            {scanner.market_lots["y5vw"][0].signature}
        )
        assert claimed == set()
