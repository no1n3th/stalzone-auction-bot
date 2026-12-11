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


def lot(quality=2, upgrade=0, price=900.0, lot_id="x", end=None, amount=1) -> Lot:
    return Lot(
        item_id="test",
        lot_id=lot_id,
        price=price,
        quality=quality,
        upgrade=upgrade,
        end_time=end,
        amount=amount,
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
        assert not ArtifactMatchFilter().check(lot(quality=0), make_ctx())
        assert not ArtifactMatchFilter().check(lot(quality=1), make_ctx())

    def test_base_levels(self):
        assert ArtifactMatchFilter().check(lot(upgrade=0), make_ctx())
        assert ArtifactMatchFilter().check(lot(upgrade=15), make_ctx())

    def test_mid_levels(self):
        assert not ArtifactMatchFilter().check(lot(quality=2, upgrade=7), make_ctx())
        assert ArtifactMatchFilter().check(lot(quality=3, upgrade=7), make_ctx())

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

    def test_mid_requires_own_sample(self):
        ctx = make_ctx(
            avg_cache={(2, 5): 1000.0, (2, 11): 2000.0},
            samples={(2, 5): 49, (2, 11): 50},
            min_sample_size=50,
        )
        assert not SampleSizeFilter().check(lot(upgrade=5), ctx)
        assert SampleSizeFilter().check(lot(upgrade=11), ctx)


class TestCompetitorWallFilter:
    def test_cheaper_wall_rejects(self):
        assert not CompetitorWallFilter().check(lot(price=950.0), make_ctx())

    def test_cheapest_passes(self):
        assert CompetitorWallFilter().check(lot(price=900.0), make_ctx())


def full_samples() -> dict[tuple[int, int], int]:
    """Every (quality, upgrade) pair holds exactly min_sample_size (50) rows."""
    return {(q, u): 50 for q in range(6) for u in range(16)}


class TestProfitFilter:
    def test_base_profitable(self):
        # avg 1000, buy 900, fee 5% => 1000*0.95-900=50 => 5.5% < 30% explicit
        ctx = make_ctx(samples=full_samples())
        assert not ProfitFilter().check(lot(price=900.0), ctx)
        # buy 700 => 950-700=250 => 35.7% >= 30%
        assert ProfitFilter().check(lot(price=700.0), ctx)

    def test_base_no_avg_rejected(self):
        ctx = make_ctx(avg_cache={}, samples=full_samples())
        assert not ProfitFilter().check(lot(), ctx)

    def test_mid_low_range(self):
        # own sale stats for +5 are sufficient (50 rows): avg_own 1200 vs
        # price 700, fee 5% => (1140-700)/700 = 62.9% >= 40.5% (tier 30 x
        # liquidity x1.35 for Особый +5..+14) -> direct pass
        ctx = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 5): 1200.0, (2, 15): 5000.0},
            samples=full_samples(),
        )
        assert ProfitFilter().check(lot(upgrade=5, price=700.0), ctx)
        # direct profit 34.3% sits BELOW the x1.35 raised threshold (40.5%);
        # a next competitor of the SAME level at 1200 gives 62.9% -> passes
        ctx_comp = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 5): 1000.0, (2, 15): 5000.0},
            samples=full_samples(),
            market_group={(2, 5): [700.0, 1200.0]},
        )
        assert not ProfitFilter().check(lot(upgrade=5, price=700.0), ctx_comp)
        # no next competitor of the same level and the direct profit is below
        # the raised mid threshold -> rejected (stock avg0 must NOT be used)
        ctx_nocomp = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 5): 1000.0, (2, 15): 5000.0},
            samples=full_samples(),
        )
        assert not ProfitFilter().check(lot(upgrade=5, price=750.0), ctx_nocomp)

    def test_mid_high_range(self):
        # +10 without OWN sale statistics (< 50 rows): judged ONLY by the
        # next competitor of the same level — 2900 -> 3600:
        # (3420-2900)/2900 = 17.9% < 40.5% (x1.35 matrix threshold)
        assert not ProfitFilter().check(lot(upgrade=10, price=2900.0), make_ctx())
        # competitor high enough to clear the raised x1.35 mid threshold
        ctx = make_ctx(market_group={(2, 10): [2900.0, 6500.0]})
        assert not ProfitFilter().check(lot(upgrade=10, price=2900.0), ctx)

    def test_mid_top_range_strict(self):
        # "База: 0 шт." junk lot (+13 overpriced at 111k, no competitors of
        # its own level, only stale stock +0 stats) must be REJECTED even
        # though the legacy P_ref(15) rule would have auto-passed it
        assert not ProfitFilter().check(lot(upgrade=13, price=3200.0), make_ctx())
        ctx_junk = make_ctx(
            avg_cache={(2, 0): 100000.0, (2, 15): 5000.0},
            samples=full_samples(),
            market_min={(2, 0): 90000.0, (2, 15): 4500.0},
        )
        assert not ProfitFilter().check(lot(upgrade=13, price=111111.0), ctx_junk)
        # with a profitable next competitor of the very same +13 clearing the
        # x1.35 raised threshold (40.5%): (7600-3200)/3200 = 137.5% -> passes
        ctx = make_ctx(market_group={(2, 13): [3200.0, 8000.0]})
        assert not ProfitFilter().check(lot(upgrade=13, price=3200.0), ctx)

    def test_mid_no_own_stats_never_uses_stock_avg(self):
        # regression: "Каблук (+7)" за 111 111 с avg0=None и без конкурентов
        ctx = make_ctx(avg_cache={(2, 15): 5000.0}, samples={(2, 15): 50})
        assert not ProfitFilter().check(lot(upgrade=7, price=111111.0), ctx)
        # avg0 hugely inflated must NOT drag the lot through
        ctx2 = make_ctx(
            avg_cache={(2, 0): 500000.0, (2, 15): 5000.0},
            samples=full_samples(),
        )
        assert not ProfitFilter().check(lot(upgrade=7, price=111111.0), ctx2)

    def test_mid_small_sample_requires_competitor(self):
        # own avg exists but sample < min_sample_size (50) -> the DB average
        # is NOT used at all: competitor-only path
        ctx = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 5): 1000.0, (2, 15): 5000.0},
            samples={(2, 0): 50, (2, 5): 2, (2, 15): 50},
        )
        assert not ProfitFilter().check(lot(upgrade=5, price=500.0), ctx)
        ctx2 = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 5): 1000.0, (2, 15): 5000.0},
            samples={(2, 0): 50, (2, 5): 2, (2, 15): 50},
            market_group={(2, 5): [500.0, 1500.0]},
        )
        assert not ProfitFilter().check(lot(upgrade=5, price=500.0), ctx2)

    def test_solntse_plus10_negative_profit_rejected(self):
        # live regression: "Солнце (+10)" за 495 000 руб. прошёл уведомление,
        # хотя следующий лот той же заточки стоил 495 555 руб. (+0.1 % чистого
        # профита после комиссии) и собственной статистики продаж не было.
        # Such a lot must be rejected outright (no stock-avg fallback).
        ctx = make_ctx(
            avg_cache={(2, 0): 3_000_000.0, (2, 15): 5000.0},
            samples={(2, 0): 50, (2, 15): 50},
            market_group={(2, 10): [495_000.0, 495_555.0]},
        )
        assert not ProfitFilter().check(lot(upgrade=10, price=495_000.0), ctx)

    def test_solntse_plus10_without_own_50_samples_rejected(self):
        # same lot, but the next competitor of the very same (q, +10) clears
        # the raised x1.35 tier threshold -> allowed via the competitor path
        ctx = make_ctx(
            avg_cache={(2, 0): 3_000_000.0, (2, 15): 5000.0},
            samples={(2, 0): 50, (2, 15): 50},
            market_group={(2, 10): [495_000.0, 800_000.0]},
        )
        assert not ProfitFilter().check(lot(upgrade=10, price=495_000.0), ctx)

    def test_liquid_threshold_table(self):
        # liquid artifact: static threshold table (fee 5% + earnings) wins,
        # q0 -> 15%; avg 1000 needs price <= 1000*0.95/1.15 ~= 826
        ctx = make_ctx(avg_cache={(0, 0): 1000.0}, samples={(0, 0): 50}, market_min={(0, 0): 800.0})
        ctx.artifact = ArtifactConfig(
            item_id="liq",
            name="L",
            category="liquid",
            min_quality=0,
            upgrades=(0, 15),
            profit_threshold_pct=None,
        )
        assert ProfitFilter().check(lot(quality=0, price=800.0), ctx)
        assert not ProfitFilter().check(lot(quality=0, price=900.0), ctx)

    def test_partial_db_average_below_min_sample_is_not_used(self):
        # min_sample_size=50: while the ring buffer for (quality, upgrade)
        # holds fewer than 50 sales, avg_price NEVER passes a lot — even an
        # ultra-discounted stock lot with 49 rows and a huge DB average is
        # rejected outright (no competitor to rescue it either)
        ctx = make_ctx(
            avg_cache={(2, 0): 10_000.0},
            samples={(2, 0): 49, (2, 15): 50},
            market_min={(2, 0): 100.0},
            min_sample_size=50,
        )
        assert not ProfitFilter().check(lot(price=100.0), ctx)
        # the exact 50th record unlocks the DB-average path again:
        # avg 1000 vs buyout 700 -> (950-700)/700 = 35.7 % >= 30 % -> pass
        ctx_full = make_ctx(avg_cache={(2, 0): 1000.0}, samples={(2, 0): 50})
        assert ProfitFilter().check(lot(price=700.0), ctx_full)

    def test_next_competitor_minus_five_percent_rejected_despite_high_db_avg(self):
        # strict net-profit ban vs the next competitor of the SAME
        # (quality, upgrade): competitor 4750 on a 5000 lot gives
        # (4512.5-5000)/5000 = -9.75 % — the lot must be rejected EVEN with
        # a huge DB average behind it; own (+15) statistics are intentionally
        # incomplete (11/50 rows), so the DB average cannot rescue the lot
        # and only a same-level competitor clearing the tier threshold can
        ctx = make_ctx(
            avg_cache={(2, 0): 10_000.0, (2, 15): 9_000.0},
            samples={(2, 0): 50, (2, 15): 11},
            market_min={(2, 15): 5000.0},
            market_group={(2, 15): [5000.0, 4750.0]},
            min_sample_size=50,
        )
        from scanner.pricing import profit_pct

        assert profit_pct(4750.0, 5000.0, ctx.fee) == pytest.approx(-9.75)
        assert not ProfitFilter().check(lot(upgrade=15, price=5000.0), ctx)
        # next competitor exactly at the lot price -> 0 % net -> also banned
        ctx_same = make_ctx(
            avg_cache={(2, 0): 10_000.0, (2, 15): 9_000.0},
            samples={(2, 0): 50, (2, 15): 11},
            market_min={(2, 15): 5000.0},
            market_group={(2, 15): [5000.0, 5000.0]},
            min_sample_size=50,
        )
        assert not ProfitFilter().check(lot(upgrade=15, price=5000.0), ctx_same)
        # a competitor whose net profit stays BELOW the tier threshold:
        # (6000*0.95-5000)/5000 = 14 % < 30 % -> still rejected...
        ctx_mid = make_ctx(
            avg_cache={(2, 0): 10_000.0, (2, 15): 9_000.0},
            samples={(2, 0): 50, (2, 15): 11},
            market_min={(2, 15): 5000.0},
            market_group={(2, 15): [5000.0, 6000.0]},
            min_sample_size=50,
        )
        assert not ProfitFilter().check(lot(upgrade=15, price=5000.0), ctx_mid)
        # ...while 7500 gives (7125-5000)/5000 = 42.5 % >= 30 % -> passes
        ctx_ok = make_ctx(
            avg_cache={(2, 0): 10_000.0, (2, 15): 9_000.0},
            samples={(2, 0): 50, (2, 15): 50},
            market_min={(2, 15): 5000.0},
            market_group={(2, 15): [5000.0, 7500.0]},
        )
        assert ProfitFilter().check(lot(upgrade=15, price=5000.0), ctx_ok)

    def test_common_quality_zero_always_rejected(self):
        ctx = make_ctx(
            avg_cache={(0, 0): 100_000.0},
            global_min_quality=0,
            upgrade_scan_mode="all",
            samples={(0, 0): 50},
            min_sample_size=50,
        )
        ctx.artifact = ctx.artifact.model_copy(update={"min_quality": 0})
        assert not ArtifactMatchFilter().check(lot(quality=0, price=1_000.0), ctx)
        assert ArtifactMatchFilter().check(lot(quality=1, price=1_000.0), ctx)
        assert ArtifactMatchFilter().check(lot(quality=2, price=1_000.0), ctx)

    def test_duplicate_price_without_50_samples_rejected(self):
        ctx = make_ctx(
            avg_cache={(2, 0): 1_000_000.0},
            samples={(2, 0): 50, (2, 10): 6},
            market_min={(2, 10): 1_111_111.0},
            market_group={(2, 10): [1_111_111.0, 1_111_111.0, 3_000_000.0]},
            min_sample_size=50,
        )
        assert not ProfitFilter().check(lot(upgrade=10, price=1_111_111.0), ctx)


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
        ctx = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 7): 1000.0},
            samples={(2, 0): 10, (2, 7): 0},
        )
        assert ProfitFilter._own_avg(ctx, 2, 7) is None

    def test_own_avg_matching_stock_with_own_samples_is_valid(self):
        ctx = make_ctx(
            avg_cache={(2, 0): 1000.0, (2, 7): 1000.0},
            samples={(2, 0): 10, (2, 7): 10},
        )
        assert ProfitFilter._own_avg(ctx, 2, 7) == 1000.0

    def test_negative_db_profit_rejected_despite_expensive_competitor(self):
        # live bug: "Глаз бури (+0)" за 1.5 млн при средней БД 1.42 млн
        # (-9.5 %) прошёл только из-за одного завышенного конкурента на рынке
        ctx = make_ctx(
            avg_cache={(2, 0): 1_420_000.0},
            samples={(2, 0): 10},
            market_min={(2, 0): 1_500_000.0},
            market_group={(2, 0): [1_500_000.0, 3_000_000.0]},
        )
        test_lot = lot(price=1_500_000.0)
        from scanner.pricing import profit_pct

        assert profit_pct(1_420_000.0, 1_500_000.0, ctx.fee) == pytest.approx(-9.5, abs=1.0)
        assert ProfitFilter().check(test_lot, ctx) is False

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


def test_sample_size_filter_threshold_10_vs_9() -> None:
    from config.artifacts import ArtifactConfig
    from models.lot import Lot
    from scanner.filters import SampleSizeFilter, ScanContext

    art = ArtifactConfig(item_id="y5vw", name="Test", category="liquid", profit_threshold_pct=15.0)
    lot = Lot(item_id="y5vw", lot_id="1", price=500_000, quality=2, upgrade=0)
    flt = SampleSizeFilter()

    ctx_9 = ScanContext(
        artifact=art,
        fee=0.05,
        fee_pct=5.0,
        earnings_by_quality={},
        avg_cache={(2, 0): 1_000_000.0},
        samples={(2, 0): 9},
        min_sample_size=10,
    )
    ctx_10 = ScanContext(
        artifact=art,
        fee=0.05,
        fee_pct=5.0,
        earnings_by_quality={},
        avg_cache={(2, 0): 1_000_000.0},
        samples={(2, 0): 10},
        min_sample_size=10,
    )
    assert flt.check(lot, ctx_9) is False
    assert flt.check(lot, ctx_10) is True


def test_f31_profit_filter_uses_market_group_only() -> None:
    import inspect

    import scanner.filters as flt_mod

    assert "engine_context" not in inspect.getsource(flt_mod)
    ctx = make_ctx(
        avg_cache={(2, 0): 1000.0},
        samples={(2, 0): 10},
        market_min={(2, 0): 700.0},
        market_group={(2, 0): [700.0, 1200.0]},
    )
    assert ProfitFilter._own_level_prices(ctx, lot(price=700.0)) == [700.0, 1200.0]


def test_market_price_twin_rejected_as_competitor(capsys: pytest.CaptureFixture[str]) -> None:
    ctx_same = make_ctx(
        avg_cache={(2, 0): 98_648.0},
        samples={(2, 0): 50},
        market_min={(2, 0): 70_000.0},
        market_group={(2, 0): [70_000.0, 70_000.0]},
    )
    assert ProfitFilter._next_competitor(lot(price=70_000.0), ctx_same) == 70_000.0
    assert ProfitFilter().check(lot(price=70_000.0), ctx_same) is False
    assert "lot_rejected_by_competitor" in capsys.readouterr().out
    # Cheaper than market (60 000 vs next 70 000 -> +10.8% net, DB avg 98 648 -> +56.2% net) -> PASSES
    ctx_cheap = make_ctx(
        threshold_provider=lambda *_a: 10.0,
        artifact=ArtifactConfig(
            item_id="5r5g",
            name="Ice Hedgehog",
            tier="A",
            min_quality=1,
            upgrades=(0, 15),
            profit_threshold_pct=10.0,
        ),
        avg_cache={(2, 0): 98_648.0},
        samples={(2, 0): 50},
        market_min={(2, 0): 60_000.0},
        market_group={(2, 0): [60_000.0, 70_000.0]},
    )
    assert ProfitFilter._next_competitor(lot(price=60_000.0), ctx_cheap) == 70_000.0
    assert ProfitFilter().check(lot(price=60_000.0), ctx_cheap) is True


def test_min_profit_rub_rejects_small_absolute_profit(capsys: pytest.CaptureFixture[str]) -> None:
    # High % profit (+42.5% vs DB avg, +35.0% vs next), but absolute profit is 450 rub < 5000 rub -> REJECTED
    ctx_small = make_ctx(
        avg_cache={(2, 0): 1_500.0},
        samples={(2, 0): 50},
        market_min={(2, 0): 1_000.0},
        market_group={(2, 0): [1_000.0, 1_421.05]},
        min_profit_rub=5_000.0,
    )
    assert ProfitFilter().check(lot(price=1_000.0), ctx_small) is False
    assert "lot_rejected_min_profit" in capsys.readouterr().out

    # Borderline case: 42 000 vs DB avg 65 000 (+19 750 rub net) -> if min_profit_rub=25 000 -> REJECTED
    ctx_border = make_ctx(
        threshold_provider=lambda *_a: 10.0,
        avg_cache={(2, 0): 65_000.0},
        samples={(2, 0): 50},
        market_min={(2, 0): 42_000.0},
        market_group={(2, 0): [42_000.0, 55_000.0]},
        min_profit_rub=25_000.0,
    )
    assert ProfitFilter().check(lot(price=42_000.0), ctx_border) is False

    # Same lot passes when min_profit_rub=5 000 (10 250 >= 5 000)
    ctx_ok = make_ctx(
        threshold_provider=lambda *_a: 10.0,
        avg_cache={(2, 0): 65_000.0},
        samples={(2, 0): 50},
        market_min={(2, 0): 42_000.0},
        market_group={(2, 0): [42_000.0, 55_000.0]},
        min_profit_rub=5_000.0,
    )
    assert ProfitFilter().check(lot(price=42_000.0), ctx_ok) is True


def test_a2_lot_start_time_deterministic_signature_and_duration() -> None:
    from datetime import UTC, datetime, timedelta

    t0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    lot_a = Lot.from_api(
        "y5vw",
        {
            "buyoutPrice": 120_000,
            "amount": 1,
            "startTime": t0.isoformat(),
            "endTime": (t0 + timedelta(hours=24)).isoformat(),
            "additional": {"qlt": 3, "ptn": 5},
        },
    )
    lot_b = Lot.from_api(
        "y5vw",
        {
            "id": "rotating-id-999",
            "buyoutPrice": 120_000,
            "amount": 1,
            "startTime": t0.isoformat(),
            "endTime": (t0 + timedelta(hours=24)).isoformat(),
            "additional": {"qlt": 3, "ptn": 5},
        },
    )
    assert lot_a.signature == lot_b.signature
    assert lot_a.duration_hours == pytest.approx(24.0)

    non_std = Lot.from_api(
        "y5vw",
        {
            "buyoutPrice": 120_000,
            "startTime": t0.isoformat(),
            "endTime": (t0 + timedelta(hours=5)).isoformat(),
            "additional": {"qlt": 3, "ptn": 0},
        },
    )
    assert non_std.duration_hours == pytest.approx(5.0)
    assert non_std.has_valid_duration is False

    ctx = make_ctx(sent_checker=lambda sig: sig == lot_b.legacy_signature)
    assert DedupFilter().check(lot_b, ctx) is False


def test_tier_plus_one_upgrade_rules() -> None:
    flt = ArtifactMatchFilter()
    zhele = ArtifactConfig(item_id="7z77", name="????", tier="B", min_quality=2)
    assert flt.check(lot(quality=2, upgrade=7), make_ctx(artifact=zhele)) is False
    assert flt.check(lot(quality=3, upgrade=7), make_ctx(artifact=zhele)) is True
    gantel = ArtifactConfig(item_id="y5yw", name="???????", tier="B", min_quality=3)
    assert flt.check(lot(quality=3, upgrade=7), make_ctx(artifact=gantel)) is False
    assert flt.check(lot(quality=4, upgrade=7), make_ctx(artifact=gantel)) is True
    kalina = ArtifactConfig(item_id="wglp", name="????? ??????", tier="S", min_quality=2)
    assert flt.check(lot(quality=2, upgrade=7), make_ctx(artifact=kalina)) is False
    assert flt.check(lot(quality=3, upgrade=7), make_ctx(artifact=kalina)) is True
    eye = ArtifactConfig(item_id="4lml", name="??????? ????", tier="S", min_quality=3)
    assert flt.check(lot(quality=3, upgrade=7), make_ctx(artifact=eye)) is True


def test_find_next_competitor_and_lot_card_rating_age() -> None:
    from datetime import UTC, datetime, timedelta

    from scanner.filters import find_next_competitor
    from utils.notify_card import build_lot_card_fields, format_lot_age

    ctx = make_ctx(market_group={(2, 0): [500_000.0, 750_000.0, 900_000.0]})
    assert find_next_competitor(lot(price=500_000.0), ctx) == 750_000.0
    assert find_next_competitor(lot(price=900_000.0), ctx) is None

    now = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)
    assert format_lot_age(None, now) == "Н/Д"
    assert format_lot_age(now - timedelta(seconds=14), now) == "⚡ 14 сек."
    assert format_lot_age(now - timedelta(minutes=2, seconds=10), now) == "2 мин. 10 сек."
    assert format_lot_age(now - timedelta(hours=1, minutes=5), now) == "1 ч. 5 мин."

    fields = {
        f["name"]: f["value"]
        for f in build_lot_card_fields(
            item_name="X",
            upgrade=0,
            quality=3,
            price=500_000.0,
            next_price=750_000.0,
            avg_price=800_000.0,
            fee_pct=5.0,
            lot_points=18,
            start_time=now - timedelta(seconds=20),
            detected_at=now,
        )
    }
    assert fields["Рейтинг лота"] == "18/20"
    assert fields["Возраст лота"] == "⚡ 20 сек."
