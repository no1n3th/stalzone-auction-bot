"""Auction scanner: per-item scan pipeline from API lots to notifications."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
import uuid
from collections import Counter
from datetime import UTC, date, datetime
from types import MappingProxyType
from typing import Any

import structlog

from analytics.seasonality import SeasonEngine
from api.client import LotsPage, PermanentApiError, StalzoneClient
from config.artifacts import LIQUID_UPGRADES, ArtifactRegistry, item_points
from config.icons import DEFAULT_ICON_CATEGORY as DEFAULT_ICON_CATEGORY
from config.icons import _icon_category_map as _icon_category_map
from config.icons import icon_category_for_id as icon_category_for_id
from config.settings import Settings
from database.engine import Database
from database.repositories.history import HistoryRepository
from database.repositories.misc import (
    MarketRepository,
    MetaStateRepository,
    SentLotsRepository,
)
from metrics.metrics import MetricsCollector
from models.events import EventType, NotificationEvent
from models.lot import Lot
from notify.base import BaseNotifier
from notify.discord import DiscordNotifier
from notify.feed import NotificationBus
from scanner.filters import ProfitFilter, ScanContext, default_chain, find_next_competitor
from utils.chart import MIN_CHART_BUCKETS, aggregate_price_buckets, render_price_chart
from utils.circuit_breaker import CircuitOpenError
from utils.dbsession import read_session, write_session
from utils.logging_config import mask_text
from utils.notify_card import (
    ARTEFACT_SUBCATEGORIES,
    LOT_CARD_TITLE,
    artifact_icon_url,
    build_lot_card_fields,
    footer_text,
    normalize_icon_url,
    rarity_hex,
    rarity_name,
)

log = structlog.get_logger(__name__)


#: minimum sale-history records in the DB to attach a price chart to a card
CHART_MIN_DB_RECORDS = 30


def _nerfed_cutoff(nerfed_at: datetime | date | None) -> datetime | None:
    if nerfed_at is None:
        return None
    if isinstance(nerfed_at, datetime):
        return nerfed_at if nerfed_at.tzinfo is not None else nerfed_at.replace(tzinfo=UTC)
    return datetime(nerfed_at.year, nerfed_at.month, nerfed_at.day, tzinfo=UTC)


PRICE_CACHE_TTL_SEC = 120.0
# Rarity scan/dispatch priority: Rare (3) -> Exceptional (4) -> Special (2) -> Legendary (5) -> Uncommon (1) -> Common (0)
RARITY_PRIORITY: dict[int, int] = {3: 0, 4: 1, 2: 2, 5: 3, 1: 4, 0: 5}

#: Fallback artefact icon sub-category used when neither ``icon_category``
#: nor the synced GitHub tree knows the exact folder for an item id.


#: Curated id -> sub-category map for the tracked artefacts, taken verbatim
#: from the EXBO-Studio/stalzone-database tree
#: (``global/icons/artefact/{sub}/{id}.png``). Used as the last-resort
#: fallback in :meth:`AuctionScanner.resolve_icon_url` so even an item that
#: is missing both from the registry config and from the synced items-db
#: cache still gets its exact icon folder instead of a guaranteed-404 guess.
class AuctionScanner:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        client: StalzoneClient,
        registry: ArtifactRegistry,
        seasons: SeasonEngine,
        bus: NotificationBus,
        metrics: MetricsCollector,
        notifiers: list[BaseNotifier] | None = None,
        preseason_provider: Any = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.client = client
        self.registry = registry
        self.seasons = seasons
        self.bus = bus
        #: every active notification channel (discord and/or telegram)
        self.notifiers: list[BaseNotifier] = list(notifiers or [])
        self.metrics = metrics
        self.preseason_provider = preseason_provider
        self.filters = default_chain()
        self.market_lots: dict[str, list[Lot]] = {}
        self._market_lots_ts: dict[str, float] = {}
        self.market_group: dict[str, dict[tuple[int, int], list[float]]] = {}
        self._perm_error_streak: dict[str, int] = {}
        self._negative_cache_until: dict[str, float] = {}
        self._market_snap_sig: dict[str, tuple[tuple[float, float, float, int], ...]] = (
            {}
        )  # shared with meta worker
        #: item_id -> display name from the items DB cache (optional)
        self.item_names: dict[str, str] = {}
        #: item_id -> icon URL (EXBO stalzone-database), wired by the container
        self.item_icons: dict[str, str] = {}
        self._chart_sem = asyncio.Semaphore(2)
        self._dispatch_tasks: set[asyncio.Task[None]] = set()
        self._price_cache: dict[
            str, tuple[dict[tuple[int, int], float], dict[tuple[int, int], int], float, int]
        ] = {}
        self._cache_gen: dict[str, int] = {}

    def invalidate(self, item_id: str) -> None:
        self._cache_gen[item_id] = self._cache_gen.get(item_id, 0) + 1
        self._price_cache.pop(item_id, None)

    def invalidate_all(self) -> None:
        for iid in set(self._price_cache) | set(self._cache_gen):
            self._cache_gen[iid] = self._cache_gen.get(iid, 0) + 1
        self._price_cache.clear()

    def invalidate_caches(self) -> None:
        self.invalidate_all()

    async def drain(self, timeout: float = 10.0) -> None:
        """Wait for background chart-render and notification dispatch tasks."""
        tasks = list(self._dispatch_tasks)
        if not tasks:
            return
        _done, pending = await asyncio.wait(tasks, timeout=max(0.05, timeout))
        for t in pending:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    def item_display_name(self, item_id: str) -> str:
        """Human-readable item name from the synced items DB (falls back to id)."""
        return self.item_names.get(item_id, "")

    def resolve_icon_url(self, item_id: str, category: str | None = None) -> str | None:
        """Exact EXBO icon URL for an item from the synced items DB paths.

        The path stored in ``item_icons`` is the repo-relative
        ``global/icons/artefact/<sub_category>/<id>.png`` taken verbatim from
        the stalzone-database tree; there is NO guessed ``amulet`` fallback —
        without a known path the icon is simply omitted (a wrong URL 404s).

        Lookup is case-insensitive (live bug: Stalzone API ids like ``Y5VW``
        vs repository file names like ``y5vw.png``), so every tracked item
        gets its thumbnail regardless of id casing.
        """
        stored = self.item_icons.get(item_id) or ""
        if not stored:
            # case-insensitive second pass over the synced icon map
            lowered = str(item_id).lower()
            for iid, path in self.item_icons.items():
                if str(iid).lower() == lowered and path:
                    stored = path
                    break
        if not stored:
            # No synced GitHub path for this item: build the raw icon URL
            # DIRECTLY from the artefact's declared sub-category — first the
            # registry config (icon_category in config/artifacts.yaml), then
            # the curated id -> folder map. Icons resolve from millisecond
            # zero of the run, without waiting for items-db sync to finish.
            art = self.registry.get(item_id)
            sub_category = getattr(art, "icon_category", None) or ""
            if sub_category and str(sub_category).lower() not in ARTEFACT_SUBCATEGORIES:
                sub_category = ""
            if not sub_category:
                lowered = str(item_id or "").strip().lower()
                for iid, cfg in ((a.item_id, a) for a in self.registry.all()):
                    cfg_sub = getattr(cfg, "icon_category", None) or ""
                    if str(iid).lower() == lowered and cfg_sub:
                        sub_category = cfg_sub
                        break
            if not sub_category:
                sub_category = icon_category_for_id(item_id)
            # Repository file names are lowercase (raw.githubusercontent is
            # case-sensitive: y5vw.png exists, Y5VW.png 404s), so normalise
            # the id segment of the directly-built raw URL.
            return artifact_icon_url(str(item_id).strip().lower(), sub_category)
        return normalize_icon_url(stored, item_id)

    async def scan_item(self, item_id: str) -> bool:
        t0 = time.monotonic()
        structlog.contextvars.bind_contextvars(scan_id=uuid.uuid4().hex[:8])
        try:
            return await self._scan_item_inner(item_id)
        finally:
            if hasattr(self.metrics, "observe"):
                self.metrics.observe("scan_duration_seconds", time.monotonic() - t0)
            structlog.contextvars.unbind_contextvars("scan_id")

    async def _scan_item_inner(self, item_id: str) -> bool:
        art = self.registry.get(item_id)
        if art is None or art.tier not in self.settings.allowed_tier_set:
            return False
        now_mono = time.monotonic()
        if self._negative_cache_until.get(item_id, 0.0) > now_mono:
            return False
        try:
            page = await self.client.get_lots(item_id, limit=self.settings.scan_limit)
            raw_lots = (
                list(page.lots)
                if isinstance(page, LotsPage) or hasattr(page, "lots")
                else list(page)
            )
            total_lots = (
                page.total if isinstance(page, LotsPage) or hasattr(page, "total") else None
            )
        except CircuitOpenError:
            log.debug("scan_deferred_circuit_open", item_id=item_id)
            return False
        except PermanentApiError as exc:
            self.market_lots[item_id] = []
            self._market_lots_ts.pop(item_id, None)
            self.metrics.inc("lots_fetch_failed")
            dyn_path = self.settings.resolve_path(
                getattr(self.settings, "dynamic_artifacts_path", "data/dynamic_artifacts.json")
            )
            evict_fn = getattr(self.registry, "evict", None)
            if callable(evict_fn) and evict_fn(item_id, dump_path=dyn_path):
                log.warning(
                    "non_tradeable_dynamic_item_evicted", item_id=item_id, error=mask_text(str(exc))
                )
                return False
            streak = self._perm_error_streak.get(item_id, 0) + 1
            self._perm_error_streak[item_id] = streak
            backoff = min(3600.0 * (2 ** (streak - 1)), 21600.0)
            self._negative_cache_until[item_id] = now_mono + backoff
            if streak == 1:
                log.warning(
                    "item_entered_negative_cache",
                    item_id=item_id,
                    backoff_sec=int(backoff),
                    error=mask_text(str(exc)),
                )
            return False
        except Exception as exc:
            ts = self._market_lots_ts.get(item_id)
            if ts is None or (now_mono - ts) > 600.0:
                self.market_lots[item_id] = []
                self._market_lots_ts.pop(item_id, None)
            self.metrics.inc("lots_fetch_failed")
            log.warning("lots_fetch_failed", item_id=item_id, error=mask_text(str(exc)))
            return False
        self._perm_error_streak.pop(item_id, None)
        self._negative_cache_until.pop(item_id, None)
        self.metrics.inc("lots_fetched", len(raw_lots))

        lots: list[Lot] = []
        allowed_durations = getattr(
            self.settings, "allowed_duration_hours_tuple", (6.0, 12.0, 24.0, 48.0)
        )
        duration_tol = float(getattr(self.settings, "lot_duration_tolerance_hours", 0.1))
        invalid_dur_logged = False
        for raw in raw_lots:
            try:
                lot = Lot.from_api(item_id, raw)
            except (ValueError, TypeError, KeyError) as exc:
                log.debug("lot_parse_skipped", item_id=item_id, error=str(exc))
                continue
            if not lot.is_valid_duration(allowed_durations, duration_tol):
                self.metrics.inc("lot_invalid_duration")
                if not invalid_dur_logged:
                    log.warning(
                        "lot_nonstandard_duration",
                        item_id=item_id,
                        duration_hours=round(lot.duration_hours or 0.0, 2),
                    )
                    invalid_dur_logged = True
            # Defensive normalisation: the Stalzone API occasionally omits or
            # mis-parses ptn/qlt extras, which used to collapse every level of
            # an item into one (quality, 0) competitor group (live bug: Магма
            # (+0) got "Следующий лот" 11 999 999 from a Магма (+15)). Buyout
            # prices must always carry their real upgrade level.
            extra = raw.get("additional") or {}
            ptn_absent = "ptn" not in extra and "upgrade" not in raw
            if ptn_absent and lot.upgrade <= 0:
                with contextlib.suppress(Exception):
                    title = str(raw.get("title") or "")
                    m = re.search(r"\+(\d{1,2})\s*$", title)
                    if m and 1 <= int(m.group(1)) <= 15:
                        lot.upgrade = int(m.group(1))
                        self.metrics.inc("lot_upgrade_inferred_from_title")
            lots.append(lot)
        limit = int(self.settings.scan_limit)
        truncated = (total_lots is not None and total_lots > len(raw_lots)) or (
            total_lots is None and len(raw_lots) >= limit
        )
        if truncated and lots:
            max_seen_q = max(item_lot.quality for item_lot in lots)
            rl = getattr(self.client, "rate_limiter", None)
            if (
                max_seen_q < int(self.settings.global_max_quality)
                and rl is not None
                and await rl.try_acquire()
            ):
                with contextlib.suppress(Exception):
                    page2 = await self.client.get_lots(item_id, limit=limit, offset=limit)
                    raw2 = (
                        list(page2.lots)
                        if isinstance(page2, LotsPage) or hasattr(page2, "lots")
                        else list(page2)
                    )
                    self.metrics.inc("lots_next_page_fetched")
                    self.metrics.inc("lots_fetched", len(raw2))
                    for raw in raw2:
                        with contextlib.suppress(ValueError, TypeError, KeyError):
                            lots.append(Lot.from_api(item_id, raw))
        self.market_lots[item_id] = lots
        self._market_lots_ts[item_id] = time.monotonic()

        # group market minimums per (quality, upgrade) + all live prices
        market_min: dict[tuple[int, int], float] = {}
        market_group: dict[tuple[int, int], list[float]] = {}
        seen_lot_ids: set[str] = set()
        for lot in lots:
            if lot.price <= 0 or lot.is_expired:
                continue
            if lot.lot_id:
                if lot.lot_id in seen_lot_ids:
                    continue
                seen_lot_ids.add(lot.lot_id)
            key = (lot.quality, lot.upgrade)
            market_group.setdefault(key, []).append(lot.price)
            if key not in market_min or lot.price < market_min[key]:
                market_min[key] = lot.price
        self.market_group[item_id] = {k: list(v) for k, v in market_group.items()}

        window_days = self.seasons.history_window_days(item_id)
        adapt_weight = self.seasons.adapt_weight(item_id)
        seasonal = self.seasons.is_seasonal(item_id)

        snap_rows = [
            {
                "quality": q,
                "upgrade": u,
                "min_price": p,
                "lots_count": sum(1 for lot_ in lots if (lot_.quality, lot_.upgrade) == (q, u)),
            }
            for (q, u), p in market_min.items()
        ]
        snap_sig = tuple(
            sorted(
                (r["quality"], r["upgrade"], float(r["min_price"]), int(r["lots_count"]))
                for r in snap_rows
            )
        )
        if self._market_snap_sig.get(item_id) != snap_sig:
            async with write_session(self.db) as w_session:
                await MarketRepository(w_session).replace_for_item(item_id, snap_rows)
            self._market_snap_sig[item_id] = snap_sig

        now_cache = time.monotonic()
        gen0 = self._cache_gen.get(item_id, 0)
        cached = self._price_cache.get(item_id)
        use_cached = (
            cached is not None
            and cached[3] == gen0
            and (now_cache - cached[2]) < PRICE_CACHE_TTL_SEC
        )
        async with read_session(self.db) as session:
            if use_cached and cached is not None:
                avg_cache = dict(cached[0])
                raw_samples = dict(cached[1])
            else:
                history = HistoryRepository(
                    session,
                    rows_per_item=self.settings.history_rows_per_item,
                    cheapest_only=self.settings.history_cheapest_only,
                )
                nerf_dt = _nerfed_cutoff(getattr(art, "nerfed_at", None))
                avg_cache = await history.get_price_cache(
                    item_id,
                    window_days=window_days,
                    fast_adapt_weight=adapt_weight,
                    monotonic_min_samples=getattr(self.settings, "monotonic_min_samples", 0),
                    min_created_at=nerf_dt,
                )
                raw_samples = await history.sample_sizes(
                    item_id, min_created_at=nerf_dt, window_days=window_days
                )
                if self._cache_gen.get(item_id, 0) == gen0:
                    self._price_cache[item_id] = (
                        dict(avg_cache),
                        dict(raw_samples),
                        time.monotonic(),
                        gen0,
                    )
            samples: dict[tuple[int, int], int] = {
                key: raw_samples.get(key, 0) for key in set(list(avg_cache) + list(market_min))
            }
            below_min = sum(
                1 for key in market_min if samples.get(key, 0) < self.settings.min_sample_size
            )
            if below_min > 0:
                log.debug(
                    "tiers_below_min_sample",
                    item_id=item_id,
                    tiers_below_min_sample=below_min,
                    min_sample_size=self.settings.min_sample_size,
                )
            meta_repo = MetaStateRepository(session)
            invalid_keys = await meta_repo.invalidated_keys()
            sent_repo = SentLotsRepository(session, cooldown_min=self.settings.notify_cooldown_min)
            all_sigs = (
                {lot.signature for lot in lots}
                | {lot.legacy_signature for lot in lots}
                | {lot.content_signature for lot in lots}
            )
            claimed = await sent_repo.sent_set(all_sigs)
            sent_sigs: set[str] = {
                sig
                for lot in lots
                for sig in (lot.signature, lot.legacy_signature)
                if sig in claimed
            }
            sent_content_sigs: set[str] = {
                lot.content_signature for lot in lots if lot.content_signature in claimed
            }

        invalidated: set[tuple[int, int]] = set()
        for state_key in invalid_keys:
            try:
                _, iid, q, u = state_key.split(":")
                if iid == item_id:
                    invalidated.add((int(q), int(u)))
            except ValueError:
                continue

        ctx = ScanContext(
            artifact=art,
            fee=self.settings.fee,
            fee_pct=self.settings.fee_pct,
            min_profit_rub=getattr(self.settings, "min_profit_rub", 5000.0),
            earnings_by_quality=self.settings.liquid_earnings_by_quality,
            avg_cache=MappingProxyType(avg_cache),
            samples=MappingProxyType(samples),
            market_min=market_min,
            market_group=market_group,
            invalidated=invalidated,
            min_sample_size=self.settings.min_sample_size,
            mid_low_mult=self.settings.mid_low_multiplier,
            mid_high_mult=self.settings.mid_high_multiplier,
            mid_top_mult=self.settings.mid_top_multiplier,
            sent_checker=lambda sig: sig in sent_sigs,
            content_sent_checker=lambda sig: sig in sent_content_sigs,
            threshold_provider=lambda iid, q, u: (
                self.registry.threshold_for(iid, q, u)
                * (
                    self.seasons.threshold_multiplier(iid)
                    if hasattr(self.seasons, "threshold_multiplier")
                    else 1.0
                )
            ),
            global_min_quality=self.settings.global_min_quality,
            global_max_quality=self.settings.global_max_quality,
            upgrade_scan_mode=self.settings.upgrade_scan_mode,
            mid_upgrade_quality_step=self.settings.mid_upgrade_quality_step,
            s_tier_mid_upgrade_min_quality=self.settings.s_tier_mid_upgrade_min_quality,
            min_lot_price_rub=self.settings.min_lot_price_rub,
        )

        season_bonus = (
            self.seasons.points_bonus(
                item_id,
                active_bonus=float(getattr(self.settings, "season_active_bonus_points", 6)),
                growth_bonus=float(getattr(self.settings, "season_growth_bonus_points", 2)),
                decline_bonus=float(getattr(self.settings, "season_decline_bonus_points", -1)),
            )
            if hasattr(self.seasons, "points_bonus")
            else (
                float(getattr(self.settings, "season_active_bonus_points", 6)) if seasonal else 0.0
            )
        )
        rarity_weights = getattr(self.settings, "points_rarity_weights", None)
        min_pts = int(getattr(self.settings, "min_lot_points", 1))
        scored_lots = [
            (
                item_points(
                    art.tier,
                    quality=item_lot.quality,
                    upgrade=item_lot.upgrade,
                    season_bonus=season_bonus,
                    rarity_weights=rarity_weights,
                ),
                item_lot,
            )
            for item_lot in lots
        ]
        ordered_lots = [
            item_lot
            for pts, item_lot in sorted(
                scored_lots,
                key=lambda pair: (-pair[0], float(pair[1].price)),
            )
            if pts >= min_pts
        ]
        rejected_counts: Counter[str] = Counter()
        for lot in ordered_lots:
            if not self._passes_filters(lot, ctx, rejected_counts):
                continue
            # In-batch anti-duplicate: claim the content signature AT THE
            # MOMENT THE FILTERS PASS — before queueing the notification.
            # Two identical lots (e.g. the same artefact at 379 999 twice in
            # one scan page) must never be dispatched as duplicates: the DB
            # sent-lots table is only written inside _on_profitable, so the
            # in-memory set below is what actually suppresses the twin.
            sig = lot.content_signature
            if sig in sent_content_sigs:
                continue
            sent_content_sigs.add(sig)
            if lot.start_time is not None and hasattr(self.metrics, "observe"):
                st = (
                    lot.start_time
                    if lot.start_time.tzinfo is not None
                    else lot.start_time.replace(tzinfo=UTC)
                )
                age_sec = max(0.0, (datetime.now(UTC) - st).total_seconds())
                self.metrics.observe("lot_age_at_detection_seconds", age_sec)
            try:
                await self._on_profitable(lot, ctx, is_mid=lot.upgrade not in LIQUID_UPGRADES)
            except Exception:
                log.exception("on_profitable_failed", item_id=item_id, signature=lot.signature)

        interesting_rejects = {
            k: v
            for k, v in rejected_counts.items()
            if k not in {"BidLotFilter", "ArtifactMatchFilter"}
        }
        if interesting_rejects:
            log.info(
                "scan_filter_rejections",
                item_id=item_id,
                mode="full",
                rejected=interesting_rejects,
            )
        await self._check_dip_buy(item_id, lots)
        return True

    def _passes_filters(
        self, lot: Lot, ctx: ScanContext, rejected: Counter[str] | None = None
    ) -> bool:
        for flt in self.filters:
            ctx.last_reject_reason = None
            if not flt.check(lot, ctx):
                name = type(flt).__name__
                reason = ctx.last_reject_reason
                label = f"{name}:{reason}" if reason else name
                if rejected is not None:
                    rejected[label] += 1
                suffix = f"{name.lower()}_{reason}" if reason else name.lower()
                self.metrics.inc(f"filter_rejected_{suffix}")
                return False
        return True

    async def _on_profitable(
        self, lot: Lot, ctx: ScanContext, is_mid: bool, *, title_override: str | None = None
    ) -> None:
        avg = ctx.avg(lot.quality, lot.upgrade)
        market_min = ctx.market_min.get((lot.quality, lot.upgrade))
        next_price = find_next_competitor(lot, ctx)
        # stock (+0) average of the same quality: reference for +1..+14 lots
        base_avg_price = ctx.avg(lot.quality, 0) if lot.upgrade > 0 else None

        async with write_session(self.db) as session:
            sent_repo = SentLotsRepository(session, cooldown_min=self.settings.notify_cooldown_min)
            claimed_lot = await sent_repo.try_claim(lot.signature, lot.item_id, lot.price)
            if not claimed_lot:
                return
            if lot.content_signature != lot.signature:
                claimed_content = await sent_repo.try_claim(
                    lot.content_signature, lot.item_id, lot.price
                )
                if not claimed_content:
                    await session.rollback()
                    return
            db_records_count = ctx.samples.get((lot.quality, lot.upgrade), 0)

        task = asyncio.create_task(
            self._dispatch_profitable(
                lot=lot,
                ctx=ctx,
                is_mid=is_mid,
                avg=avg,
                market_min=market_min,
                next_price=next_price,
                base_avg_price=base_avg_price,
                db_records_count=db_records_count,
                title_override=title_override,
            ),
            name=f"dispatch:{lot.item_id}:{lot.signature[:8]}",
        )
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._dispatch_tasks.discard)

    async def _dispatch_profitable(
        self,
        *,
        lot: Lot,
        ctx: ScanContext,
        is_mid: bool,
        avg: float | None,
        market_min: float | None,
        next_price: float | None,
        base_avg_price: float | None,
        db_records_count: int,
        title_override: str | None = None,
    ) -> None:
        published = False
        try:

            icon_url = self.resolve_icon_url(
                lot.item_id,
                getattr(ctx.artifact, "icon_category", None)
                or getattr(ctx.artifact, "category", None),
            )
            item_name = ctx.artifact.name or self.item_display_name(lot.item_id) or lot.item_id
            # sharpened lot with zero sale rows for its exact (quality, upgrade)
            # tier in the DB: the card must not show a foreign (+0) average there
            no_db_sales = db_records_count == 0 and lot.upgrade > 0
            own_samples = ctx.sample(lot.quality, lot.upgrade)
            own_avg = ProfitFilter._own_avg(ctx, lot.quality, lot.upgrade)
            has_own_stats = lot.upgrade == 0 or (
                own_avg is not None and own_samples >= self.settings.min_sample_size
            )
            # Chart gating: more than CHART_MIN_DB_RECORDS sale rows AND at least
            # MIN_CHART_BUCKETS aggregated time buckets — otherwise the "chart"
            # degenerates into one lonely point (live bug: 35 same-day rows ->
            # single column, giant grey volume bar, Y axis from zero).
            chart_png: bytes | None = None
            if self.settings.chart_enabled and db_records_count > CHART_MIN_DB_RECORDS:
                chart_png = await self._render_chart(lot, item_name=item_name)
            has_chart = chart_png is not None

            event_type = EventType.MID_LOT if is_mid else EventType.LOT
            # canonical card payload shared by every channel: Discord renders the
            # same structure through build_embed(), Telegram receives it verbatim
            # via event.fields["card"] (title + ordered fields + single footer).
            # Sharpened lots without enough own sale statistics get avg_price=None
            # so the card never renders the stock (+0) price as their own average.
            detected_at = datetime.now(UTC)
            season_bonus = (
                float(getattr(self.settings, "season_active_bonus_points", 6))
                if self.seasons.is_seasonal(lot.item_id)
                else 0.0
            )
            lot_pts = item_points(
                ctx.artifact.tier,
                quality=lot.quality,
                upgrade=lot.upgrade,
                season_bonus=season_bonus,
                rarity_weights=getattr(self.settings, "points_rarity_weights", None),
            )
            card_avg = avg
            card = {
                "card": True,
                "title": title_override or LOT_CARD_TITLE,
                "color": rarity_hex(lot.quality),
                "icon_url": icon_url,
                "fields": build_lot_card_fields(
                    item_name=item_name,
                    upgrade=lot.upgrade,
                    quality=lot.quality,
                    price=lot.price,
                    next_price=next_price,
                    avg_price=card_avg,
                    fee_pct=self.settings.fee_pct,
                    db_records_count=db_records_count,
                    has_own_avg=has_own_stats,
                    base_avg_price=base_avg_price,
                    no_db_sales=no_db_sales,
                    min_sample_size=self.settings.min_sample_size,
                    lot_points=lot_pts,
                    start_time=lot.start_time,
                    detected_at=detected_at,
                ),
                "footer": footer_text(db_records_count, detected_at),
                "end_time": lot.end_time.isoformat() if lot.end_time else None,
            }
            event = NotificationEvent(
                event_type=event_type,
                item_id=lot.item_id,
                title=title_override or f"{'Промежуточная заточка' if is_mid else LOT_CARD_TITLE}",
                fields={
                    "card": card,
                    "icon_url": icon_url,
                    "item_name": item_name,
                    "quality": lot.quality,
                    "upgrade": lot.upgrade,
                    "price": lot.price,
                    "avg": avg,
                    "market_min": market_min,
                    "next_price": next_price,
                    "fee_pct": self.settings.fee_pct,
                    "db_records_count": db_records_count,
                    "no_db_sales": no_db_sales,
                    "base_avg_price": base_avg_price,
                    "has_chart": has_chart,
                    "lot_points": lot_pts,
                    "end_time": lot.end_time.isoformat() if lot.end_time else None,
                },
                detected_at=detected_at,
                lot_signature=lot.signature,
            )
            await self.bus.publish(event)
            delivered_any = not bool(self.notifiers)

            if self.notifiers:
                discord = next((n for n in self.notifiers if isinstance(n, DiscordNotifier)), None)
                if discord is not None:
                    try:
                        embed = discord.build_embed(
                            lot,
                            item_name=item_name,
                            avg_price=card_avg,
                            next_price=next_price,
                            market_min=market_min,
                            title=title_override,
                            icon_url=icon_url,
                            db_records_count=db_records_count,
                            has_chart=chart_png is not None,
                            detected_at=event.detected_at,
                            base_avg_price=base_avg_price,
                            has_own_avg=has_own_stats,
                            lot_points=lot_pts,
                        )
                        if lot.end_time is not None and isinstance(embed, dict):
                            embed.setdefault("end_time", lot.end_time.isoformat())
                        await discord.enqueue(lot.signature, embed, event.detected_at, chart_png)
                        delivered_any = True
                    except Exception as exc:
                        log.error(
                            "discord_enqueue_failed", item_id=lot.item_id, error=mask_text(str(exc))
                        )
                for notifier in self.notifiers:
                    if notifier is discord:
                        continue
                    try:
                        renderable = notifier.render_event(event, item_name=item_name)
                        await notifier.enqueue(
                            lot.signature, renderable, event.detected_at, chart_png
                        )
                        delivered_any = True
                    except Exception as exc:
                        log.error(
                            "notifier_enqueue_failed",
                            channel=getattr(notifier, "channel", type(notifier).__name__),
                            item_id=lot.item_id,
                            error=mask_text(str(exc)),
                        )
            if not delivered_any:
                raise RuntimeError("all_notifiers_enqueue_failed")
            published = True
            await asyncio.shield(self._stamp_published(lot))
            self.metrics.inc("mid_level_hits" if is_mid else "lots_profitable")
            await asyncio.shield(self._stamp_queued(lot))
        except Exception:
            log.exception(
                "dispatch_profitable_failed",
                item_id=lot.item_id,
                signature=lot.signature,
            )
            if not published:
                with contextlib.suppress(Exception):
                    async with write_session(self.db) as rel_session:
                        await SentLotsRepository(
                            rel_session, cooldown_min=self.settings.notify_cooldown_min
                        ).release(lot.signature, lot.content_signature)
        except BaseException:
            if not published:
                with contextlib.suppress(Exception):
                    async with write_session(self.db) as rel_session:
                        await SentLotsRepository(
                            rel_session, cooldown_min=self.settings.notify_cooldown_min
                        ).release(lot.signature, lot.content_signature)
            raise

    async def _stamp_published(self, lot: Lot) -> None:
        with contextlib.suppress(Exception):
            async with write_session(self.db) as p_session:
                await SentLotsRepository(
                    p_session, cooldown_min=self.settings.notify_cooldown_min
                ).mark_published(lot.signature, lot.content_signature)

    async def _stamp_queued(self, lot: Lot) -> None:
        with contextlib.suppress(Exception):
            async with write_session(self.db) as q_session:
                await SentLotsRepository(
                    q_session, cooldown_min=self.settings.notify_cooldown_min
                ).mark_queued(lot.signature, lot.content_signature)

    async def evaluate_fresh_lots(self, item_id: str, raw_lots: list[dict[str, Any]]) -> int:
        """Evaluate newly posted 48h lots fetched by fresh_lots_worker."""
        art = self.registry.get(item_id)
        if art is None or art.tier not in self.settings.allowed_tier_set:
            return 0
        now = datetime.now(UTC)
        max_age = int(getattr(self.settings, "fresh_48h_max_age_sec", 300))
        candidates: list[Lot] = []
        for raw in raw_lots:
            try:
                lot = Lot.from_api(item_id, raw)
            except (ValueError, TypeError, KeyError):
                continue
            if lot.price <= 0 or lot.is_expired:
                continue
            if lot.duration_hours is None or abs(lot.duration_hours - 48.0) > 0.1:
                continue
            if lot.start_time is None:
                continue
            st = (
                lot.start_time
                if lot.start_time.tzinfo is not None
                else lot.start_time.replace(tzinfo=UTC)
            )
            if (now - st).total_seconds() > max_age:
                continue
            candidates.append(lot)
        if not candidates:
            return 0

        existing_group = self.market_group.get(item_id, {})
        missing_groups = {
            (lot.quality, lot.upgrade)
            for lot in candidates
            if (lot.quality, lot.upgrade) not in existing_group
        }
        if missing_groups:
            with contextlib.suppress(Exception):
                await self.scan_item(item_id)

        market_group = {k: list(v) for k, v in self.market_group.get(item_id, {}).items()}
        for lot in candidates:
            grp = market_group.setdefault((lot.quality, lot.upgrade), [])
            if not any(abs(p - lot.price) <= 1e-9 for p in grp):
                grp.append(lot.price)
        market_min = {k: min(v) for k, v in market_group.items() if v}

        window_days = self.seasons.history_window_days(item_id)
        adapt_weight = self.seasons.adapt_weight(item_id)
        seasonal = self.seasons.is_seasonal(item_id)
        nerf_dt = _nerfed_cutoff(getattr(art, "nerfed_at", None))
        async with read_session(self.db) as session:
            history = HistoryRepository(
                session,
                rows_per_item=self.settings.history_rows_per_item,
                cheapest_only=self.settings.history_cheapest_only,
            )
            avg_cache = await history.get_price_cache(
                item_id,
                window_days=window_days,
                fast_adapt_weight=adapt_weight,
                monotonic_min_samples=getattr(self.settings, "monotonic_min_samples", 0),
                min_created_at=nerf_dt,
            )
            raw_samples = await history.sample_sizes(
                item_id, min_created_at=nerf_dt, window_days=window_days
            )
            samples = {k: raw_samples.get(k, 0) for k in set(list(avg_cache) + list(market_min))}
            invalid_keys = await MetaStateRepository(session).invalidated_keys()
            sent_repo = SentLotsRepository(session, cooldown_min=self.settings.notify_cooldown_min)
            all_sigs = (
                {cand.signature for cand in candidates}
                | {cand.legacy_signature for cand in candidates}
                | {cand.content_signature for cand in candidates}
            )
            claimed = await sent_repo.sent_set(all_sigs)
            sent_sigs = {
                s
                for cand in candidates
                for s in (cand.signature, cand.legacy_signature)
                if s in claimed
            }
            sent_content_sigs = {
                cand.content_signature for cand in candidates if cand.content_signature in claimed
            }

        invalidated: set[tuple[int, int]] = set()
        for state_key in invalid_keys:
            with contextlib.suppress(ValueError):
                _, iid, q, u = state_key.split(":")
                if iid == item_id:
                    invalidated.add((int(q), int(u)))

        ctx = ScanContext(
            artifact=art,
            fee=self.settings.fee,
            fee_pct=self.settings.fee_pct,
            min_profit_rub=getattr(self.settings, "min_profit_rub", 5000.0),
            earnings_by_quality=self.settings.liquid_earnings_by_quality,
            avg_cache=avg_cache,
            samples=samples,
            market_min=market_min,
            market_group=market_group,
            invalidated=invalidated,
            min_sample_size=self.settings.min_sample_size,
            mid_low_mult=self.settings.mid_low_multiplier,
            mid_high_mult=self.settings.mid_high_multiplier,
            mid_top_mult=self.settings.mid_top_multiplier,
            sent_checker=lambda sig: sig in sent_sigs,
            content_sent_checker=lambda sig: sig in sent_content_sigs,
            threshold_provider=lambda iid, q, u: (
                self.registry.threshold_for(iid, q, u) * self.seasons.threshold_multiplier(iid)
            ),
            global_min_quality=self.settings.global_min_quality,
            global_max_quality=self.settings.global_max_quality,
            upgrade_scan_mode=self.settings.upgrade_scan_mode,
            mid_upgrade_quality_step=self.settings.mid_upgrade_quality_step,
            s_tier_mid_upgrade_min_quality=self.settings.s_tier_mid_upgrade_min_quality,
            min_lot_price_rub=self.settings.min_lot_price_rub,
        )

        found = 0
        rejected_counts: Counter[str] = Counter()
        min_pts = int(getattr(self.settings, "min_lot_points", 1))
        season_bonus = (
            float(getattr(self.settings, "season_active_bonus_points", 6)) if seasonal else 0.0
        )
        rarity_weights = getattr(self.settings, "points_rarity_weights", None)
        for lot in candidates:
            pts = item_points(
                art.tier,
                quality=lot.quality,
                upgrade=lot.upgrade,
                season_bonus=season_bonus,
                rarity_weights=rarity_weights,
            )
            if pts < min_pts:
                continue
            if not self._passes_filters(lot, ctx, rejected_counts):
                continue
            if lot.content_signature in sent_content_sigs:
                continue
            sent_content_sigs.add(lot.content_signature)
            await self._on_profitable(
                lot,
                ctx,
                is_mid=lot.upgrade not in LIQUID_UPGRADES,
                title_override="⚡ Новый лот (48ч)",
            )
            self.metrics.inc("fresh_48h_lots_found")
            found += 1
        interesting_rejects = {
            k: v
            for k, v in rejected_counts.items()
            if k not in {"BidLotFilter", "ArtifactMatchFilter"}
        }
        if interesting_rejects:
            log.info(
                "scan_filter_rejections",
                item_id=item_id,
                mode="fresh_48h",
                rejected=interesting_rejects,
            )
        return found

    def chart_title(self, item_name: str, quality: int, upgrade: int) -> str:
        """Human-readable chart title: ``Кристалл Изнанки • Исключительный (+15)``."""
        name = item_name or "?"
        return f"{name} • {rarity_name(quality)} (+{upgrade})"

    async def _render_chart(self, lot: Lot, item_name: str = "") -> bytes | None:
        """Render the price-history chart, or ``None`` when it is pointless.

        Uses raw intra-day sale points (``sale_points``) instead of the daily
        rollup, so a burst of same-day sales no longer collapses into a single
        column. After adaptive bucketing the chart is only worth rendering when
        at least ``MIN_CHART_BUCKETS`` (4) time buckets remain — with fewer
        points there is no line to speak of and the axes look broken.
        """
        try:
            async with read_session(self.db) as session:
                history = HistoryRepository(
                    session, rows_per_item=self.settings.history_rows_per_item
                )
                points = await history.sale_points(lot.item_id, lot.quality, lot.upgrade, days=30)
            buckets = aggregate_price_buckets(points)
            if len(buckets) < MIN_CHART_BUCKETS:
                return None
            title = self.chart_title(
                item_name or self.item_display_name(lot.item_id) or lot.item_id,
                lot.quality,
                lot.upgrade,
            )
            async with self._chart_sem:
                return await asyncio.to_thread(
                    render_price_chart,
                    title,
                    buckets,
                    lot.price,
                    None,
                    rarity_hex(lot.quality),
                )
        except Exception as exc:
            log.warning("chart_render_failed", error=str(exc))
            return None

    async def _check_dip_buy(self, item_id: str, lots: list[Lot]) -> None:
        if not getattr(self.settings, "season_notifications_enabled", False):
            return
        if self.preseason_provider is None or not self.seasons.is_seasonal(item_id):
            return
        cheapest: dict[tuple[int, int], float] = {}
        for lot in lots:
            key = (lot.quality, lot.upgrade)
            if lot.price > 0 and (key not in cheapest or lot.price < cheapest[key]):
                cheapest[key] = lot.price
        for (quality, upgrade), price in cheapest.items():
            event = await self.seasons.check_dip_buy(
                self.preseason_provider, item_id, quality, upgrade, price
            )
            if event is not None:
                from scanner.workers import _meta_cooldown_allow, _meta_cooldown_stamp
                from utils.fanout import publish_and_fanout

                cooldown_min = int(getattr(self.settings, "meta_notify_cooldown_min", 180))
                if not await _meta_cooldown_allow(self.db, event, cooldown_min):
                    continue
                self.metrics.inc("seasonal_events")
                name = self.item_display_name(item_id)
                enqueue_key = event.lot_signature or f"dip:{item_id}:{quality}:{upgrade}"
                await publish_and_fanout(
                    self.bus, self.notifiers, event, item_name=name, dedup_key=enqueue_key
                )
                await _meta_cooldown_stamp(self.db, event)
