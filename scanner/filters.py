"""Filter chain for auction lots: match -> dedup -> sample -> wall -> profit."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol

from config.artifacts import ArtifactConfig
from models.lot import Lot
from scanner.pricing import (
    effective_threshold_pct,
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
    min_sample_size: int = 50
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
    A mid level with insufficient *own* sample size is still let through to
    ``ProfitFilter`` — but only so it can be judged against the next live
    competitor of the very same upgrade level; ProfitFilter never falls back
    to the stock (+0) average for such lots.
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
    """Base (+0): profit vs avg >= tier threshold. Sharpenings (+1..+15): the
    same evaluation with the x1.6 illiquid-upgrade penalty applied to the tier
    threshold, so intermediate levels only notify on real discounts.

    A sharpened lot WITHOUT enough own sale statistics (``avg_own is None``
    or ``ctx.sample(q, lvl) < ctx.min_sample_size``) is never judged by the
    stock (+0) average and never auto-passed through the legacy P_ref rule:
    it can pass ONLY via a profitable next live competitor of the very same
    ``(quality, upgrade)`` group; with no such competitor the lot is rejected.
    """

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        q, lvl = lot.quality, lot.upgrade
        # tier-aware effective threshold (registry provider wins when wired):
        # tier base x liquidity matrix «Quality × Upgrade» — NET of the fee
        threshold = ctx.tier_threshold_for(lot.item_id, q, lot.price, lvl)
        avg_own = self._own_avg(ctx, q, lvl)
        # The DB average only counts as a skip/pass reference once the ring
        # buffer for this exact (quality, upgrade) pair holds at least
        # min_sample_size (50) sales: below that it is statistically useless.
        own_samples = ctx.sample(q, lvl)
        own_avg_usable = (
            avg_own is not None and own_samples >= ctx.min_sample_size
        )
        if lot.upgrade > 0:
            # Sharpened lots (+1..+14 intermediates AND tracked +15) without
            # enough OWN sale statistics in the DB must never be judged by the
            # stock (+0) average — live runs produced junk notifications like
            # "Каблук (+7)" за 111 111 руб. with "База: 0 шт." and "Нет
            # конкурентов". target for the direct evaluation is ONLY avg_own
            # with samples >= min_sample_size; otherwise the lot passes only
            # via a profitable next competitor of the very same (q, lvl), and
            # is rejected outright when no such competitor exists.
            if own_avg_usable and profit_pct(avg_own, lot.price, ctx.fee) <= 0.0:
                # The DB knows a real (non-stock) average for this exact
                # (quality, upgrade) tier: a NEGATIVE/zero net profit against
                # it disqualifies the lot outright — no inflated market
                # competitor can rescue it (live bug: "Глаз бури (+0)" за
                # 1.5 млн при средней БД 1.42 млн (-9.5 %) прошёл только из-за
                # одного дорогого следующего лота на аукционе).
                return False
            if not own_avg_usable:
                # insufficient own sale statistics (< 50 rows): the DB average
                # is NOT used to skip/pass the lot — it may pass ONLY via a
                # profitable next competitor of the very same (q, lvl)
                return self._next_competitor_profitable(lot, ctx, threshold)
        if lvl == 0:
            # Base lots: legacy evaluation — own (+0) average first, then the
            # P_ref rule calibrated on the base threshold (avg0 IS the own
            # average for a +0 lot, so no cross-level leakage happens here).
            avg0 = ctx.avg(q, 0)
            samples0 = ctx.sample(q, 0)
            # Hard ban for loss-making stock lots: when the DB knows a
            # SUFFICIENT (>= min_sample_size) (+0) average and the net profit
            # from it is NOT positive, the lot can never pass — not via
            # P_ref(0) and not via an inflated market competitor (live bug:
            # "Глаз бури (+0)" за 1.5 млн при средней БД 1.42 млн (-9.5 %)
            # прошёл только из-за дорогого следующего лота на аукционе).
            if avg0 is not None and samples0 >= ctx.min_sample_size:
                if profit_pct(avg0, lot.price, ctx.fee) <= 0.0:
                    return False
            nxt0 = self._next_competitor(lot, ctx)
            if nxt0 is not None:
                net_next0 = profit_pct(nxt0, lot.price, ctx.fee)
                if net_next0 <= 0.0 or net_next0 < threshold:
                    return False
            target = avg_own if avg_own is not None else avg0
            if (
                target is not None
                and samples0 >= ctx.min_sample_size
                and profit_pct(target, lot.price, ctx.fee) >= threshold
            ):
                return True
            base_threshold = ctx.tier_threshold_for(lot.item_id, q, lot.price, 0)
            p0 = (
                p_ref(avg0, ctx.fee, base_threshold)
                if avg0 is not None and samples0 >= ctx.min_sample_size
                else None
            )
            if p0 is not None and lot.price <= p0:
                return True
            return self._next_competitor_profitable(lot, ctx, threshold)
        # Sharpened lots WITH enough own sale statistics: judged ONLY by the
        # direct comparison against avg_own (the concrete (quality, upgrade)
        # average from the DB) and by the next live competitor of the very
        # same level. The stock (+0) average must never leak into the verdict
        # via the legacy mid_level_profitable/P_ref auto-pass: live runs
        # produced junk notifications like "Солнце (+10)" за 495 000 руб. при
        # следующем лоте 495 555 руб. (-4.9% профита!) — such lots are now
        # rejected unless their own stats or a profitable same-level
        # competitor clear the raised liquidity-matrix threshold.
        nxt = self._next_competitor(lot, ctx)
        if nxt is not None:
            net_next = profit_pct(nxt, lot.price, ctx.fee)
            if net_next <= 0.0 or net_next < threshold:
                return False
        if own_avg_usable:
            own_profit = profit_pct(avg_own, lot.price, ctx.fee)
            if own_profit >= threshold:
                return True
        return self._next_competitor_profitable(lot, ctx, threshold)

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
    def _own_level_prices(ctx: ScanContext, lot: Lot) -> list[float]:
        """Live buyout prices of this exact (quality, upgrade) group.

        Hard isolation rule (live bug: Магма (+0) saw the next lot price
        11 999 999 coming from a Магма (+15)): competitors are ONLY ever
        collected from the very same ``(quality, upgrade)`` pair — different
        upgrade levels are never mixed into one competitor group.

        Sources, in order: the full ``market_group`` snapshot keyed strictly
        by ``(lot.quality, lot.upgrade)``, then the engine context's shared
        market-lots table filtered by the same pair, then the single known
        group minimum (which belongs to this level by construction).
        """
        key = (lot.quality, lot.upgrade)
        group = getattr(ctx, "market_group", None) or {}
        if key in group:
            return [float(p) for p in group[key] if float(p) > 0]
        engine_ctx = getattr(ctx, "engine_context", None)
        if engine_ctx is not None:
            try:
                return [
                    float(lot_.price)
                    for lot_ in engine_ctx.market_lots.get(lot.item_id, [])
                    if (lot_.quality, lot_.upgrade) == key and lot_.price > 0
                ]
            except Exception:  # pragma: no cover - defensive
                pass
        group_min = ctx.market_min.get(key)
        return [float(group_min)] if group_min is not None else []

    @staticmethod
    def _next_competitor(lot: Lot, ctx: ScanContext) -> float | None:
        """Next (second cheapest) live buyout of the very same group.

        ``None`` when no competitor above this lot exists on the auction.
        """
        key = (lot.quality, lot.upgrade)
        group_map = getattr(ctx, "market_group", None) or {}
        engine_ctx = getattr(ctx, "engine_context", None)
        if key not in group_map and engine_ctx is None:
            return None
        group = sorted(ProfitFilter._own_level_prices(ctx, lot))
        others = [p for p in group if p > lot.price]
        return others[0] if others else None

    @staticmethod
    def _next_competitor_profitable(lot: Lot, ctx: ScanContext, threshold: float) -> bool:
        """Market path: the next competitor must clear the NET threshold.

        Strict rules (live bug: "Солнце (+10)" за 495 000 прошла из-за
        следующего лота 495 555 — профит -4.9 %): when a next competitor of
        the very same ``(quality, upgrade)`` pair exists, its net profit
        ``profit_pct(next_price, lot.price, fee)`` must be STRICTLY positive
        and at least ``threshold`` — lots whose next lot sits at (or below)
        their own price, or only ``-5.0 %`` away, never pass here, and the
        DB average can no longer rescue them either.
        """
        nxt = ProfitFilter._next_competitor(lot, ctx)
        if nxt is None:
            return False
        net = profit_pct(nxt, lot.price, ctx.fee)
        return net > 0.0 and net >= threshold


def default_chain() -> list[Filter]:
    return [
        BidLotFilter(),
        ArtifactMatchFilter(),
        DedupFilter(),
        SampleSizeFilter(),
        CompetitorWallFilter(),
        ProfitFilter(),
    ]
