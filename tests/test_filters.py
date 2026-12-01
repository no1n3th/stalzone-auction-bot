"""Filter chain tests incl. mid-level profit scenarios."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from config.artifacts import ArtifactConfig
from models.lot import Lot
from scanner.filters import (
    ArtifactMatchFilter,
    BidLotFilter,
    CompetitorWallFilter,
    DedupFilter,
    ProfitFilter,
    SampleSizeFilter,
    ScanContext,
)


def make_ctx(**over) -> ScanContext:
    ctx = ScanContext(
        artifact=ArtifactConfig(
            item_id="test",
            name="Test",
            category="illiquid",
            min_quality=2,
            upgrades=(0, 15),
            profit_threshold_pct=30.0,
        ),
        fee=0.05,
        fee_pct=5.0,
        earnings_by_quality={0: 10, 1: 12, 2: 16, 3: 14, 4: 18, 5: 23},
        avg_cache={(2, 0): 1000.0, (2, 15): 5000.0},
        samples={(2, 0): 10, (2, 15): 10},
        market_min={(2, 0): 900.0, (2, 15): 4500.0},
        min_sample_size=5,
    )
    for k, v in over.items():
        setattr(ctx, k, v)
    return ctx


def lot(quality=2, upgrade=0, price=900.0, lot_id="x", end=None) -> Lot:
    return Lot(
        item_id="test", lot_id=lot_id, price=price, quality=quality, upgrade=upgrade, end_time=end
    )


class TestBidLotFilter:
    def test_zero_price_rejected(self):
        assert not BidLotFilter().check(lot(price=0), make_ctx())

    def test_expired_rejected(self):
        past = datetime.now(UTC) - timedelta(hours=1)
        assert not BidLotFilter().check(lot(end=past), make_ctx())

    def test_ok(self):
        assert BidLotFilter().check(lot(), make_ctx())


class TestArtifactMatchFilter:
    def test_quality_gate(self):
        assert not ArtifactMatchFilter().check(lot(quality=1), make_ctx())

    def test_base_levels(self):
        assert ArtifactMatchFilter().check(lot(upgrade=0), make_ctx())
        assert ArtifactMatchFilter().check(lot(upgrade=15), make_ctx())

    def test_mid_levels(self):
        assert ArtifactMatchFilter().check(lot(upgrade=7), make_ctx())

    def test_level_1_rejected(self):
        assert not ArtifactMatchFilter().check(lot(upgrade=1), make_ctx())


class TestDedupFilter:
    def test_sent_lot_rejected(self):
        ctx = make_ctx(sent_checker=lambda sig: True)
        assert not DedupFilter().check(lot(), ctx)

    def test_new_lot_passes(self):
        ctx = make_ctx(sent_checker=lambda sig: False)
        assert DedupFilter().check(lot(), ctx)

    def test_no_checker_passes(self):
        assert DedupFilter().check(lot(), make_ctx())


class TestSampleSizeFilter:
    def test_base_requires_sample(self):
        ctx = make_ctx(samples={(2, 0): 3, (2, 15): 10})
        assert not SampleSizeFilter().check(lot(upgrade=0), ctx)

    def test_base_ok(self):
        assert SampleSizeFilter().check(lot(upgrade=0), make_ctx())

    def test_invalidated_skipped(self):
        ctx = make_ctx(invalidated={(2, 0)})
        assert not SampleSizeFilter().check(lot(upgrade=0), ctx)

    def test_mid_requires_valid_base(self):
        ctx = make_ctx(samples={(2, 0): 3, (2, 15): 10})
        assert not SampleSizeFilter().check(lot(upgrade=5), ctx)  # low-range needs base 0
        assert SampleSizeFilter().check(lot(upgrade=11), ctx)  # high-range needs base 15


class TestCompetitorWallFilter:
    def test_cheaper_wall_rejects(self):
        assert not CompetitorWallFilter().check(lot(price=950.0), make_ctx())

    def test_cheapest_passes(self):
        assert CompetitorWallFilter().check(lot(price=900.0), make_ctx())


class TestProfitFilter:
    def test_base_profitable(self):
        # avg 1000, buy 900, fee 5% => 1000*0.95-900=50 => 5.5% < 30% explicit
        assert not ProfitFilter().check(lot(price=900.0), make_ctx())
        # buy 700 => 950-700=250 => 35.7% >= 30%
        assert ProfitFilter().check(lot(price=700.0), make_ctx())

    def test_base_no_avg_rejected(self):
        ctx = make_ctx(avg_cache={})
        assert not ProfitFilter().check(lot(), ctx)

    def test_mid_low_range(self):
        # P_ref(0) = 1000*0.95/1.30 = 730.77; *1.01 = 738.08
        assert ProfitFilter().check(lot(upgrade=5, price=700.0), make_ctx())
        assert not ProfitFilter().check(lot(upgrade=5, price=750.0), make_ctx())

    def test_mid_high_range(self):
        # P_ref(15) = 5000*0.95/1.30 = 3653.85; *0.80 = 2923.08
        assert ProfitFilter().check(lot(upgrade=10, price=2900.0), make_ctx())
        assert not ProfitFilter().check(lot(upgrade=10, price=3000.0), make_ctx())

    def test_mid_top_range_strict(self):
        # P_ref(15)*0.90 = 3288.46; and price < min15 (4500)
        assert ProfitFilter().check(lot(upgrade=13, price=3200.0), make_ctx())
        # price >= min15 rejected even if below P_ref*0.9
        ctx = make_ctx(market_min={(2, 0): 900.0, (2, 15): 3100.0})
        assert not ProfitFilter().check(lot(upgrade=13, price=3200.0), ctx)

    def test_liquid_threshold_table(self):
        ctx = make_ctx(avg_cache={(0, 0): 1000.0}, samples={(0, 0): 10}, market_min={(0, 0): 800.0})
        ctx.artifact = ArtifactConfig(
            item_id="liq",
            name="L",
            category="liquid",
            min_quality=0,
            upgrades=(0, 15),
            profit_threshold_pct=None,
        )
        # quality 0 -> threshold 15%; avg 1000, fee 5%: need price <= 826
        assert ProfitFilter().check(lot(quality=0, price=800.0), ctx)
        assert not ProfitFilter().check(lot(quality=0, price=900.0), ctx)
