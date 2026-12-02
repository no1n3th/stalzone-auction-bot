"""Filter chain for auction lots: match -> dedup -> sample -> wall -> profit."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol

from config.artifacts import ArtifactConfig
from models.lot import Lot
from scanner.pricing import (
    effective_threshold_pct,
    mid_level_profitable,
    p_ref,
    profit_pct,
)


class SentChecker(Protocol):
    def __call__(self, signature: str) -> bool: ...


@dataclass
class ScanContext:
    artifact: ArtifactConfig
    fee: float
    fee_pct: float
    earnings_by_quality: dict[int, float]
    avg_cache: dict[tuple[int, int], float] = field(default_factory=dict)
    samples: dict[tuple[int, int], int] = field(default_factory=dict)
    market_min: dict[tuple[int, int], float] = field(default_factory=dict)
    #: all live buyout prices per (quality, upgrade) — used by ProfitFilter to
    #: judge mid upgrades against the next competitor of the very same level
    market_group: dict[tuple[int, int], list[float]] = field(default_factory=dict)
    invalidated: set[tuple[int, int]] = field(default_factory=set)
    min_sample_size: int = 5
    mid_low_mult: float = 1.01
    mid_high_mult: float = 0.80
    mid_top_mult: float = 0.90
    sent_checker: SentChecker | None = None
    #: content-signature checker (item_id, quality, upgrade, round(price)) —
    #: anti-spam dedup independent of the rotating lot id
    content_sent_checker: SentChecker | None = None
    #: registry-aware effective threshold (tier x upgrade multiplier); when
    #: provided it overrides the static per-artifact threshold in ProfitFilter
    threshold_provider: Callable[[str, int, float, int], float] | None = None

    def threshold_for(self, quality: int) -> float:
        return effective_threshold_pct(
            self.artifact.profit_threshold_pct,
            quality,
            self.fee_pct,
            self.earnings_by_quality,
        )

    def tier_threshold_for(self, item_id: str, quality: int, price: float, upgrade: int) -> float:
        """Tier-based threshold with the +1..+14 illiquid-upgrade penalty."""
        if self.threshold_provider is not None:
            return float(self.threshold_provider(item_id, quality, price, upgrade))
        base = self.artifact.profit_threshold_pct
        if base is None:
            return self.threshold_for(quality)
        from config.artifacts import upgrade_threshold_mult

        return base * upgrade_threshold_mult(upgrade)

    def avg(self, quality: int, upgrade: int) -> float | None:
        return self.avg_cache.get((quality, upgrade))

    def sample(self, quality: int, upgrade: int) -> int:
        return self.samples.get((quality, upgrade), 0)


class Filter:
    def check(self, lot: Lot, ctx: ScanContext) -> bool:  # pragma: no cover - interface
        raise NotImplementedError


class BidLotFilter(Filter):
    """Only lots with a buyout price are tradeable for us."""

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        return lot.price > 0 and not lot.is_expired


class ArtifactMatchFilter(Filter):
    """Quality gate + tracked upgrade levels (base 0/15 and mid 2..14)."""

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        art = ctx.artifact
        if lot.quality < art.effective_min_quality:
            return False
        if lot.upgrade in art.upgrades:
            return True
        return 2 <= lot.upgrade <= 14  # intermediate levels are always considered


class DedupFilter(Filter):
    """Anti-spam dedup: exact lot id AND the content signature.

    Live runs showed one and the same listing posted 3–4 times per minute
    under fresh lot ids; ``(item_id, quality, upgrade, round(price))`` stays
    stable across those reposts, so identical lots at the same price are
    suppressed for the whole ``notify_cooldown_min`` window.
    """

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        if ctx.sent_checker is not None and ctx.sent_checker(lot.signature):
            return False
        if ctx.content_sent_checker is not None and ctx.content_sent_checker(
            lot.content_signature
        ):
            return False
        return True


class SampleSizeFilter(Filter):
    """Base levels need enough sales history and a valid (not invalidated) average.

    Mid levels need valid base references (P_ref(0) / P_ref(15) per rule).
    """

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        q, lvl = lot.quality, lot.upgrade
        if lvl in ctx.artifact.upgrades:
            if (q, lvl) in ctx.invalidated:
                return False
            return ctx.avg(q, lvl) is not None and ctx.sample(q, lvl) >= ctx.min_sample_size
        # mid level: require the base reference(s) used by its rule
        base = (q, 0) if 2 <= lvl <= 9 else (q, 15)
        if base in ctx.invalidated:
            return False
        return ctx.avg(*base) is not None and ctx.sample(*base) >= ctx.min_sample_size


class CompetitorWallFilter(Filter):
    """Skip lots that are not the cheapest in their group (a cheaper wall exists)."""

    def __init__(self, tolerance: float = 1.0) -> None:
        self.tolerance = tolerance

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        group_min = ctx.market_min.get((lot.quality, lot.upgrade))
        if group_min is None:
            return True
        return lot.price <= group_min * self.tolerance


class ProfitFilter(Filter):
    """Base (+0/+15): profit vs avg >= tier threshold. Mid (+1..+14): the same
    evaluation with the x1.6 illiquid-upgrade penalty applied to the tier
    threshold, so intermediate sharpening only notifies on real discounts.

    When a mid level has no own sale history (its ``avg`` is inherited from
    the stock +0 average) the lot is not auto-passed on that stock price:
    the profit is judged strictly against the raised threshold — either from
    the next competitor of the *same* upgrade, or from the +0 base average.
    """

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        q, lvl = lot.quality, lot.upgrade
        # tier-aware effective threshold (registry provider wins when wired)
        threshold = ctx.tier_threshold_for(lot.item_id, q, lot.price, lvl)
        if lvl in ctx.artifact.upgrades:
            avg = ctx.avg(q, lvl)
            if avg is None:
                return False
            return profit_pct(avg, lot.price, ctx.fee) >= threshold
        # intermediate upgrade (+1..+14): never auto-passed on the raw stock price
        avg_own = self._own_avg(ctx, q, lvl)
        avg0 = ctx.avg(q, 0)
        avg15 = ctx.avg(q, 15)
        # legacy P_ref rules are calibrated for the *base* tier threshold;
        # the x1.6 illiquid-upgrade penalty applies to the direct comparison
        # against own/stock averages and next competitors only
        base_threshold = ctx.tier_threshold_for(lot.item_id, q, lot.price, 0)
        p0 = p_ref(avg0, ctx.fee, base_threshold) if avg0 is not None else None
        p15 = p_ref(avg15, ctx.fee, base_threshold) if avg15 is not None else None
        min15 = ctx.market_min.get((q, 15))
        # own history for this exact sharpening first, otherwise the +0 base
        target = avg_own if avg_own is not None else avg0
        if target is not None and profit_pct(target, lot.price, ctx.fee) >= threshold:
            return True
        # competitor-based fallback: the next (cheapest higher) lot of the
        # very same upgrade level
        return self._next_competitor_profitable(lot, ctx, threshold) or mid_level_profitable(
            lvl,
            lot.price,
            p0,
            p15,
            min15,
            low_mult=ctx.mid_low_mult,
            high_mult=ctx.mid_high_mult,
            top_mult=ctx.mid_top_mult,
        )

    @staticmethod
    def _own_avg(ctx: ScanContext, quality: int, upgrade: int) -> float | None:
        """Avg sale price of this exact (quality, upgrade) tier only.

        The pricing cache may share one average across neighbouring upgrade
        levels; a value identical to the stock (+0) average is NOT own
        statistics for a +1..+14 lot, so it must not leak into the check.
        """
        own = ctx.avg_cache.get((quality, upgrade))
        if own is None:
            return None
        stock = ctx.avg_cache.get((quality, 0))
        if stock is not None and abs(own - stock) < 1e-9:
            return None
        return own

    @staticmethod
    def _next_competitor_profitable(lot: Lot, ctx: ScanContext, threshold: float) -> bool:
        group = sorted(getattr(ctx, "market_group", {}).get((lot.quality, lot.upgrade), []))
        others = [p for p in group if p > lot.price]
        if not others:
            return False
        return profit_pct(others[0], lot.price, ctx.fee) >= threshold


def default_chain() -> list[Filter]:
    return [
        BidLotFilter(),
        ArtifactMatchFilter(),
        DedupFilter(),
        SampleSizeFilter(),
        CompetitorWallFilter(),
        ProfitFilter(),
    ]
