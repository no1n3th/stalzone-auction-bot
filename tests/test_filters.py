"""Filter chain tests incl. mid-level profit scenarios."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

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
        # own sale stats for +5 are sufficient: avg_own 1000 vs price 700,
        # fee 5% => (950-700)/700 = 35.7% but the mid threshold is x1.6 (48%)
        # -> direct profit not enough; a next competitor of the SAME level at
        # 1200 gives (1140-700)/700 = 62.9% >= 48% -> lot passes
        ctx = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 5): 1000.0, (2, 15): 5000.0},
            samples={(2, 0): 10, (2, 5): 10, (2, 15): 10},
            market_group={(2, 5): [700.0, 1200.0]},
        )
        assert ProfitFilter().check(lot(upgrade=5, price=700.0), ctx)
        # no next competitor of the same level and the direct profit is below
        # the raised mid threshold -> rejected (stock avg0 must NOT be used)
        ctx_nocomp = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 5): 1000.0, (2, 15): 5000.0},
            samples={(2, 0): 10, (2, 5): 10, (2, 15): 10},
        )
        assert not ProfitFilter().check(lot(upgrade=5, price=750.0), ctx_nocomp)

    def test_mid_high_range(self):
        # +10 without own sales history: judged ONLY by the next competitor
        # of the same level — 2900 -> 3600: (3420-2900)/2900 = 17.9% < 48%
        assert not ProfitFilter().check(lot(upgrade=10, price=2900.0), make_ctx())
        # competitor high enough to clear the raised x1.6 mid threshold
        ctx = make_ctx(market_group={(2, 10): [2900.0, 6500.0]})
        assert ProfitFilter().check(lot(upgrade=10, price=2900.0), ctx)

    def test_mid_top_range_strict(self):
        # "База: 0 шт." junk lot (+13 overpriced at 111k, no competitors of
        # its own level, only stale stock +0 stats) must be REJECTED even
        # though the legacy P_ref(15) rule would have auto-passed it
        assert not ProfitFilter().check(lot(upgrade=13, price=3200.0), make_ctx())
        ctx_junk = make_ctx(
            avg_cache={(2, 0): 100000.0, (2, 15): 5000.0},
            samples={(2, 0): 10, (2, 15): 10},
            market_min={(2, 0): 90000.0, (2, 15): 4500.0},
        )
        assert not ProfitFilter().check(lot(upgrade=13, price=111111.0), ctx_junk)
        # with a profitable next competitor of the very same +13 it passes
        ctx = make_ctx(market_group={(2, 13): [3200.0, 8000.0]})
        assert ProfitFilter().check(lot(upgrade=13, price=3200.0), ctx)

    def test_mid_no_own_stats_never_uses_stock_avg(self):
        # regression: "Каблук (+7)" за 111 111 с avg0=None и без конкурентов
        ctx = make_ctx(avg_cache={(2, 15): 5000.0}, samples={(2, 15): 10})
        assert not ProfitFilter().check(lot(upgrade=7, price=111111.0), ctx)
        # avg0 hugely inflated must NOT drag the lot through
        ctx2 = make_ctx(
            avg_cache={(2, 0): 500000.0, (2, 15): 5000.0},
            samples={(2, 0): 10, (2, 15): 10},
        )
        assert not ProfitFilter().check(lot(upgrade=7, price=111111.0), ctx2)

    def test_mid_small_sample_requires_competitor(self):
        # own avg exists but sample < min_sample_size -> competitor-only path
        ctx = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 5): 1000.0, (2, 15): 5000.0},
            samples={(2, 0): 10, (2, 5): 2, (2, 15): 10},
        )
        assert not ProfitFilter().check(lot(upgrade=5, price=500.0), ctx)
        ctx2 = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 5): 1000.0, (2, 15): 5000.0},
            samples={(2, 0): 10, (2, 5): 2, (2, 15): 10},
            market_group={(2, 5): [500.0, 1500.0]},
        )
        assert ProfitFilter().check(lot(upgrade=5, price=500.0), ctx2)

    def test_solntse_plus10_negative_profit_rejected(self):
        # live regression: "Солнце (+10)" за 495 000 руб. прошёл уведомление,
        # хотя следующий лот той же заточки стоил 495 555 руб. (-4.9 % чистого
        # профита после комиссии) и собственной статистики продаж не было.
        # Such a lot must be rejected outright (no stock-avg fallback).
        ctx = make_ctx(
            avg_cache={(2, 0): 3_000_000.0, (2, 15): 5000.0},
            samples={(2, 0): 10, (2, 15): 10},
            market_group={(2, 10): [495_000.0, 495_555.0]},
        )
        assert not ProfitFilter().check(lot(upgrade=10, price=495_000.0), ctx)

    def test_solntse_plus10_profitable_competitor_passes(self):
        # same lot, but the next competitor of the very same (q, +10) clears
        # the raised x1.6 tier threshold -> allowed via the competitor path
        ctx = make_ctx(
            avg_cache={(2, 0): 3_000_000.0, (2, 15): 5000.0},
            samples={(2, 0): 10, (2, 15): 10},
            market_group={(2, 10): [495_000.0, 800_000.0]},
        )
        assert ProfitFilter().check(lot(upgrade=10, price=495_000.0), ctx)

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


class TestHardIsolationAndLossBan:
    """Live-run regressions: cross-level competitor leakage and loss lots."""

    def test_magma_plus0_never_sees_plus15_as_next_competitor(self):
        # live bug: Магма (+0) за 9 998 888 получила "Следующий лот"
        # 11 999 999 от Магма (+15) — levels must never be mixed
        ctx = make_ctx(
            avg_cache={(2, 0): 10_000_000.0},
            samples={(2, 0): 10},
            market_min={(2, 0): 9_998_888.0, (2, 15): 11_999_999.0},
            market_group={
                (2, 0): [9_998_888.0],
                (2, 15): [11_999_999.0],
            },
        )
        assert not ProfitFilter()._next_competitor_profitable(
            lot(upgrade=0, price=9_998_888.0), ctx, 30.0
        )
        prices = ProfitFilter._own_level_prices(ctx, lot(upgrade=0, price=9_998_888.0))
        assert 11_999_999.0 not in prices
        # no same-level competitor above the buyout -> "Нет конкурентов"
        assert ProfitFilter().check(lot(upgrade=0, price=9_998_888.0), ctx) is False

    def test_own_avg_matching_stock_is_not_own_stats(self):
        # a pricing cache that shares one average across neighbouring levels
        # must not fake "own statistics" for a sharpened lot
        ctx = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 7): 1000.0},
            samples={(2, 0): 10, (2, 7): 10},
        )
        assert ProfitFilter._own_avg(ctx, 2, 7) is None

    def test_negative_db_profit_rejected_despite_expensive_competitor(self):
        # live bug: "Глаз бури (+0)" за 1.5 млн при средней БД 1.42 млн
        # (-9.5 %) прошёл только из-за одного завышенного конкурента на рынке
        ctx = make_ctx(
            avg_cache={(2, 0): 1_420_000.0},
            samples={(2, 0): 10},
            market_min={(2, 0): 1_500_000.0},
            market_group={(2, 0): [1_500_000.0, 3_000_000.0]},
        )
        l = lot(price=1_500_000.0)
        from scanner.pricing import profit_pct

        assert profit_pct(1_420_000.0, 1_500_000.0, ctx.fee) == pytest.approx(-9.5, abs=1.0)
        assert ProfitFilter().check(l, ctx) is False

    def test_plus15_below_tier_threshold_rejected(self):
        # +15 uses the 1.0x tier threshold; competitor profit below it fails
        ctx = make_ctx(
            avg_cache={(2, 15): 4500.0},
            samples={(2, 15): 10},
            market_group={(2, 15): [4600.0]},
        )
        # own profit: 4500*0.95-4700 < 0 -> hard ban even vs competitor
        assert ProfitFilter().check(lot(upgrade=15, price=4700.0), ctx) is False
        # own profit ~ -5 % -> rejected regardless of the next competitor
        ctx_neg = make_ctx(
            avg_cache={(2, 15): 4300.0},
            samples={(2, 15): 10},
            market_group={(2, 15): [4500.0, 4550.0]},
        )
        assert ProfitFilter().check(lot(upgrade=15, price=4500.0), ctx_neg) is False

    def test_mid_without_stats_requires_clearing_raised_threshold(self):
        # +10 without own stats: next competitor at +0.7% net profit is far
        # below the x1.6 raised tier threshold -> rejected
        ctx = make_ctx(
            avg_cache={(2, 0): 1000.0},
            samples={(2, 0): 10},
            market_group={(2, 10): [1000.0, 1100.0]},
        )
        assert ProfitFilter().check(lot(upgrade=10, price=1000.0), ctx) is False

    def test_stock_negative_db_profit_rejected_despite_competitor(self):
        # hard ban for lvl == 0: "Глаз бури (+0)" за 1.5 млн при средней БД
        # 1.42 млн (профит -9.5 %) must NEVER pass — neither via P_ref(0)
        # nor via an inflated same-level market competitor
        ctx = make_ctx(
            avg_cache={(2, 0): 1_420_000.0},
            samples={(2, 0): 10},
            market_min={(2, 0): 1_500_000.0},
            market_group={(2, 0): [1_500_000.0, 3_000_000.0]},
        )
        from scanner.pricing import profit_pct

        assert profit_pct(1_420_000.0, 1_500_000.0, ctx.fee) == pytest.approx(-9.5, abs=1.0)
        assert ProfitFilter().check(lot(upgrade=0, price=1_500_000.0), ctx) is False
        # zero-profit boundary is banned as well (profit <= 0 -> reject)
        ctx_zero = make_ctx(
            avg_cache={(2, 0): 1000.0},
            samples={(2, 0): 10},
            market_min={(2, 0): 1000.0},
            market_group={(2, 0): [1000.0, 5000.0]},
        )
        assert ProfitFilter().check(lot(upgrade=0, price=950.0), ctx_zero) is False
        # sanity: a genuinely cheap stock lot still passes normally
        ctx_ok = make_ctx(
            avg_cache={(2, 0): 1000.0},
            samples={(2, 0): 10},
            market_min={(2, 0): 500.0},
            market_group={(2, 0): [500.0]},
        )
        assert ProfitFilter().check(lot(upgrade=0, price=500.0), ctx_ok) is True
