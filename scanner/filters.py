"""Filter chain for auction lots: match -> dedup -> sample -> wall -> profit."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import structlog

from config.artifacts import ArtifactConfig
from models.lot import Lot
from scanner.pricing import (
    effective_threshold_pct,
    p_ref,
    profit_pct,
    profit_with_fee,
)


class SentChecker(Protocol):
    def __call__(self, signature: str) -> bool: ...


@dataclass
class ScanContext:
    artifact: ArtifactConfig
    fee: float
    fee_pct: float
    earnings_by_quality: dict[int, float]
    avg_cache: Mapping[tuple[int, int], float] = field(default_factory=dict)
    samples: Mapping[tuple[int, int], int] = field(default_factory=dict)
    market_min: dict[tuple[int, int], float] = field(default_factory=dict)
    #: all live buyout prices per (quality, upgrade) — used by ProfitFilter to
    #: judge mid upgrades against the next competitor of the very same level
    market_group: dict[tuple[int, int], list[float]] = field(default_factory=dict)
    invalidated: set[tuple[int, int]] = field(default_factory=set)
    min_sample_size: int = 10
    min_profit_rub: float = 0.0
    mid_low_mult: float = 1.01
    mid_high_mult: float = 0.80
    mid_top_mult: float = 0.90
    sent_checker: SentChecker | None = None
    #: content-signature checker (item_id, quality, upgrade, round(price)) —
    #: anti-spam dedup independent of the rotating lot id
    content_sent_checker: SentChecker | None = None
    #: registry-aware effective threshold (tier x upgrade multiplier); when
    #: provided it overrides the static per-artifact threshold in ProfitFilter
    threshold_provider: Callable[[str, int, int], float] | None = None
    global_min_quality: int = 1
    global_max_quality: int = 5
    upgrade_scan_mode: str = "tier_plus_one"
    mid_upgrade_quality_step: int = 1
    s_tier_mid_upgrade_min_quality: int = 3
    min_lot_price_rub: float = 0.0
    last_reject_reason: str | None = None

    def threshold_for(self, quality: int) -> float:
        return effective_threshold_pct(
            self.artifact.profit_threshold_pct,
            quality,
            self.fee_pct,
            self.earnings_by_quality,
        )

    def tier_threshold_for(self, item_id: str, quality: int, upgrade: int) -> float:
        """Tier-based threshold with the +1..+14 illiquid-upgrade penalty."""
        if self.threshold_provider is not None:
            return float(self.threshold_provider(item_id, quality, upgrade))
        base = self.artifact.profit_threshold_pct
        if base is None:
            return self.threshold_for(quality)
        from config.artifacts import upgrade_threshold_mult

        return base * upgrade_threshold_mult(upgrade)

    def avg(self, quality: int, upgrade: int) -> float | None:
        return self.avg_cache.get((quality, upgrade))

    def sample(self, quality: int, upgrade: int) -> int:
        return self.samples.get((quality, upgrade), 0)


log = structlog.get_logger(__name__)


class Filter:
    def check(self, lot: Lot, ctx: ScanContext) -> bool:  # pragma: no cover - interface
        raise NotImplementedError


class BidLotFilter(Filter):
    """Only lots with a buyout price are tradeable for us."""

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        return lot.price > 0 and not lot.is_expired


class ArtifactMatchFilter(Filter):
    """Quality gate + tier-aware upgrade levels (tier_plus_one / base_only / all)."""

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        art = ctx.artifact
        min_q = max(1, art.effective_min_quality, int(ctx.global_min_quality))
        if lot.quality < min_q or lot.quality > int(ctx.global_max_quality):
            return False
        if lot.price < float(ctx.min_lot_price_rub):
            return False
        mode = str(ctx.upgrade_scan_mode or "tier_plus_one")
        if mode == "base_only":
            return lot.upgrade in (0, 15)
        if mode == "all":
            return 0 <= lot.upgrade <= 15
        if art.tier == "S":
            return (
                (0 <= lot.upgrade <= 15)
                if lot.quality >= int(ctx.s_tier_mid_upgrade_min_quality)
                else (lot.upgrade in (0, 15))
            )
        if lot.quality >= art.effective_min_quality + int(ctx.mid_upgrade_quality_step):
            return 0 <= lot.upgrade <= 15
        return lot.upgrade in (0, 15)


class DedupFilter(Filter):
    """Anti-spam dedup: exact lot id AND the content signature.

    Live runs showed one and the same listing posted 3–4 times per minute
    under fresh lot ids; ``(item_id, quality, upgrade, round(price))`` stays
    stable across those reposts, so identical lots at the same price are
    suppressed for the whole ``notify_cooldown_min`` window.
    """

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        if ctx.sent_checker is not None and (
            ctx.sent_checker(lot.signature) or ctx.sent_checker(lot.legacy_signature)
        ):
            return False
        return not (
            ctx.content_sent_checker is not None and ctx.content_sent_checker(lot.content_signature)
        )


class SampleSizeFilter(Filter):
    """Every tracked level requires at least min_sample_size (10) own sales."""

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        q, lvl = lot.quality, lot.upgrade
        if (q, lvl) in ctx.invalidated:
            return False
        return ctx.avg(q, lvl) is not None and ctx.sample(q, lvl) >= ctx.min_sample_size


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
    it is rejected unconditionally until ``min_sample_size`` own sales exist.
    """

    def check(self, lot: Lot, ctx: ScanContext) -> bool:
        q, lvl = lot.quality, lot.upgrade
        # tier-aware effective threshold (registry provider wins when wired):
        # tier base x liquidity matrix «Quality × Upgrade» — NET of the fee
        threshold = ctx.tier_threshold_for(lot.item_id, q, lvl)
        avg_own = self._own_avg(ctx, q, lvl)
        # The DB average only counts as a skip/pass reference once the ring
        # buffer for this exact (quality, upgrade) pair holds at least
        # min_sample_size (10) sales: below that it is statistically useless.
        own_samples = ctx.sample(q, lvl)
        own_avg_usable = avg_own is not None and own_samples >= ctx.min_sample_size
        if lot.upgrade > 0:
            # Sharpened lots (+1..+14 intermediates AND tracked +15) without
            # enough OWN sale statistics in the DB must never be judged by the
            # stock (+0) average — live runs produced junk notifications like
            # "Каблук (+7)" за 111 111 руб. with "База: 0 шт." and "Нет
            # конкурентов". target for the direct evaluation is ONLY avg_own
            # with samples >= min_sample_size; otherwise the lot is rejected
            # outright (SampleSizeFilter and ProfitFilter both require own stats).
            if (
                own_avg_usable
                and avg_own is not None
                and profit_pct(avg_own, lot.price, ctx.fee) <= 0.0
            ):
                # The DB knows a real (non-stock) average for this exact
                # (quality, upgrade) tier: a NEGATIVE/zero net profit against
                # it disqualifies the lot outright — no inflated market
                # competitor can rescue it (live bug: "Глаз бури (+0)" за
                # 1.5 млн при средней БД 1.42 млн (-9.5 %) прошёл только из-за
                # одного дорогого следующего лота на аукционе).
                return False
            if not own_avg_usable:
                return False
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
            if avg0 is None or samples0 < ctx.min_sample_size:
                return False
            if profit_pct(avg0, lot.price, ctx.fee) <= 0.0:
                return False
            min_rub = float(getattr(ctx, "min_profit_rub", 0.0) or 0.0)
            nxt0 = self._next_competitor(lot, ctx)
            if nxt0 is not None:
                net_next0 = profit_pct(nxt0, lot.price, ctx.fee)
                if net_next0 < competitor_gate(threshold):
                    ctx.last_reject_reason = "competitor"
                    log.debug(
                        "lot_rejected_by_competitor",
                        item_id=lot.item_id,
                        price=lot.price,
                        next_price=nxt0,
                        net_next_pct=round(net_next0, 2),
                    )
                    return False
            target = avg_own if avg_own is not None else avg0
            if target is not None:
                profit_avg0_rub = profit_with_fee(target, lot.price, ctx.fee)
                if min_rub > 0.0 and profit_avg0_rub < min_rub:
                    ctx.last_reject_reason = "min_profit"
                    log.info(
                        "lot_rejected_min_profit",
                        item_id=lot.item_id,
                        price=lot.price,
                        avg_price=target,
                        profit_rub=round(profit_avg0_rub, 2),
                        min_profit_rub=min_rub,
                    )
                    return False
                if profit_pct(target, lot.price, ctx.fee) >= threshold:
                    return True
            return lot.price <= p_ref(avg0, ctx.fee, ctx.tier_threshold_for(lot.item_id, q, 0))
        # Sharpened lots WITH enough own sale statistics: judged ONLY by the
        # direct comparison against avg_own (the concrete (quality, upgrade)
        # average from the DB) and by the next live competitor of the very
        # same level. The stock (+0) average must never leak into the verdict
        # via the legacy mid_level_profitable/P_ref auto-pass: live runs
        # produced junk notifications like "Солнце (+10)" за 495 000 руб. при
        # следующем лоте 495 555 руб. (-4.9% профита!) — such lots are now
        # rejected unless their own stats or a profitable same-level
        # competitor clear the raised liquidity-matrix threshold.
        min_rub = float(getattr(ctx, "min_profit_rub", 0.0) or 0.0)
        nxt = self._next_competitor(lot, ctx)
        if nxt is not None:
            net_next = profit_pct(nxt, lot.price, ctx.fee)
            if net_next < competitor_gate(threshold):
                ctx.last_reject_reason = "competitor"
                log.debug(
                    "lot_rejected_by_competitor",
                    item_id=lot.item_id,
                    price=lot.price,
                    next_price=nxt,
                    net_next_pct=round(net_next, 2),
                )
                return False
        if not (own_avg_usable and avg_own is not None):
            return False
        profit_avg_rub = profit_with_fee(avg_own, lot.price, ctx.fee)
        if min_rub > 0.0 and profit_avg_rub < min_rub:
            ctx.last_reject_reason = "min_profit"
            log.info(
                "lot_rejected_min_profit",
                item_id=lot.item_id,
                price=lot.price,
                avg_price=avg_own,
                profit_rub=round(profit_avg_rub, 2),
                min_profit_rub=min_rub,
            )
            return False
        return profit_pct(avg_own, lot.price, ctx.fee) >= threshold

    @staticmethod
    def _own_avg(ctx: ScanContext, quality: int, upgrade: int) -> float | None:
        """Avg sale price of this exact (quality, upgrade) tier only.

        Own statistics are determined strictly by the presence of recorded
        sales for ``(quality, upgrade)`` (``samples > 0``), never by comparing
        values against the stock (+0) average.
        """
        if ctx.samples.get((quality, upgrade), 0) <= 0:
            return None
        return ctx.avg_cache.get((quality, upgrade))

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
        group_min = ctx.market_min.get(key)
        return [float(group_min)] if group_min is not None else []

    @staticmethod
    def _next_competitor(lot: Lot, ctx: ScanContext) -> float | None:
        return find_next_competitor(lot, ctx)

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
        return net > 0.0 and net >= competitor_gate(threshold)


def find_next_competitor(lot: Lot, ctx: ScanContext) -> float | None:
    """Next cheapest active buyout in the same (quality, upgrade) snapshot."""
    key = (lot.quality, lot.upgrade)
    group_map = getattr(ctx, "market_group", None) or {}
    if key not in group_map:
        return None
    prices = [float(p) for p in group_map[key] if float(p) > 0]
    if not prices:
        return None
    remaining: list[float] = []
    removed = False
    for p in prices:
        if not removed and abs(p - float(lot.price)) <= 1e-9:
            removed = True
            continue
        remaining.append(p)
    if not removed and remaining:
        remaining.sort()
        remaining.pop(0)
    candidates = [p for p in remaining if p >= float(lot.price) - 1e-9]
    return min(candidates) if candidates else None


def competitor_gate(threshold: float) -> float:
    """Minimum net profit (%) required against the next same-level competitor."""
    return max(3.0, float(threshold) * 0.5)


def default_chain() -> list[Filter]:
    return [
        BidLotFilter(),
        ArtifactMatchFilter(),
        DedupFilter(),
        SampleSizeFilter(),
        CompetitorWallFilter(),
        ProfitFilter(),
    ]
