"""Auction scanner: per-item scan pipeline from API lots to notifications."""

from __future__ import annotations

import asyncio
import contextlib
import re
from datetime import UTC, datetime
from typing import Any

import structlog

from analytics.seasonality import SeasonEngine
from api.client import StalcraftClient
from config.artifacts import ArtifactRegistry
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
from scanner.filters import ProfitFilter, ScanContext, default_chain
from utils.chart import MIN_CHART_BUCKETS, aggregate_price_buckets, render_price_chart
from utils.notify_card import (
    ARTEFACT_SUBCATEGORIES,
    LOT_CARD_TITLE,
    artifact_icon_url,
    build_lot_card_fields,
    footer_text,
    icon_url_for,
    normalize_icon_url,
    rarity_hex,
    rarity_name,
)

log = structlog.get_logger(__name__)
_CHART_SEMAPHORE = asyncio.Semaphore(2)

#: minimum sale-history records in the DB to attach a price chart to a card
CHART_MIN_DB_RECORDS = 30
# Rarity scan/dispatch priority: Rare (3) -> Exceptional (4) -> Special (2) -> Legendary (5) -> Uncommon (1) -> Common (0)
RARITY_PRIORITY: dict[int, int] = {3: 0, 4: 1, 2: 2, 5: 3, 1: 4, 0: 5}

#: Fallback artefact icon sub-category used when neither ``icon_category``
#: nor the synced GitHub tree knows the exact folder for an item id.
DEFAULT_ICON_CATEGORY = "other_arts"

#: Curated id -> sub-category map for the tracked artefacts, taken verbatim
#: from the EXBO-Studio/stalzone-database tree
#: (``global/icons/artefact/{sub}/{id}.png``). Used as the last-resort
#: fallback in :meth:`AuctionScanner.resolve_icon_url` so even an item that
#: is missing both from the registry config and from the synced items-db
#: cache still gets its exact icon folder instead of a guaranteed-404 guess.
ICON_CATEGORY_BY_ID: dict[str, str] = {
    # --- biochemical (1) ---
    "y5vw": "biochemical",
    # --- electrophysical (1) ---
    "y5m3": "electrophysical",
    # --- other_arts (102) ---
    "9n7z": "other_arts", "4lml": "other_arts", "wg53": "other_arts", "y5w3": "other_arts", "kqgy": "other_arts",
    "y5k0": "other_arts", "wglp": "other_arts", "rn1z": "other_arts", "j3p6": "other_arts", "qodk": "other_arts",
    "jkq7": "other_arts", "ljn2": "other_arts", "5rd1": "other_arts", "ljpq": "other_arts", "g34p": "other_arts",
    "5rwq": "other_arts", "gyq5": "other_arts", "kqr0": "other_arts", "qo06": "other_arts", "y5jk": "other_arts",
    "qoq6": "other_arts", "wgwz": "other_arts", "7z77": "other_arts", "k3rv": "other_arts", "q10k": "other_arts",
    "6goy": "other_arts", "49zn": "other_arts", "jky6": "other_arts", "w4jo": "other_arts", "wgko": "other_arts",
    "gy06": "other_arts", "5r5g": "other_arts", "lj0j": "other_arts", "4lpo": "other_arts", "5rg1": "other_arts",
    "kqoj": "other_arts", "y5ro": "other_arts", "qo59": "other_arts", "wgzd": "other_arts", "zypm": "other_arts",
    "5rzo": "other_arts", "q1lk": "other_arts", "yq3o": "other_arts", "w4no": "other_arts", "zyrm": "other_arts",
    "gyg5": "other_arts", "y5yw": "other_arts", "5rpq": "other_arts", "ljrj": "other_arts", "4l7p": "other_arts",
    "jkml": "other_arts", "j306": "other_arts", "rnkl": "other_arts", "zjzn": "other_arts", "k3yv": "other_arts",
    "gy7p": "other_arts", "kq4v": "other_arts", "04yr": "other_arts", "qokj": "other_arts", "kqp0": "other_arts",
    "rnvg": "other_arts", "jkj4": "other_arts", "zy7y": "other_arts", "1kdg": "other_arts", "y54z": "other_arts",
    "wg3p": "other_arts", "4lkp": "other_arts", "wgr3": "other_arts", "gyln": "other_arts", "zyqk": "other_arts",
    "qo94": "other_arts", "4lrn": "other_arts", "5rm0": "other_arts", "kqj3": "other_arts", "4l1r": "other_arts",
    "51l0": "other_arts", "zymn": "other_arts", "1kw1": "other_arts", "zyo9": "other_arts", "gyjg": "other_arts",
    "5r04": "other_arts", "9nml": "other_arts", "zyv9": "other_arts", "1k96": "other_arts", "9nd0": "other_arts",
    "gyn0": "other_arts", "zy32": "other_arts", "9n1w": "other_arts", "9nvy": "other_arts", "wg62": "other_arts",
    "gyv6": "other_arts", "1k4q": "other_arts", "gypg": "other_arts", "5r34": "other_arts", "gy10": "other_arts",
    "wgvd": "other_arts", "zyly": "other_arts", "1kv2": "other_arts", "5rog": "other_arts", "y5nz": "other_arts",
    "zyw2": "other_arts", "p6qz2": "other_arts",
}


def icon_category_for_id(item_id: str) -> str:
    """Best-effort artefact icon sub-category for a bare item id.

    Checks the curated :data:`ICON_CATEGORY_BY_ID` map case-insensitively;
    falls back to ``other_arts`` (the generic artefact folder) so the built
    URL always points at a real repository directory.
    """
    lowered = str(item_id or "").strip().lower()
    return ICON_CATEGORY_BY_ID.get(lowered, DEFAULT_ICON_CATEGORY)


class AuctionScanner:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        client: StalcraftClient,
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
        self._market_snap_sig: dict[str, tuple[tuple[int, int, float, int], ...]] = {}  # shared with meta worker
        #: item_id -> display name from the items DB cache (optional)
        self.item_names: dict[str, str] = {}
        #: item_id -> icon URL (EXBO stalzone-database), wired by the container
        self.item_icons: dict[str, str] = {}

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
        url = normalize_icon_url(stored, item_id)
        if item_id and item_id not in url:
            # The repository file name may differ from the Stalzone API id by
            # letter case (live bug: y5vw.png vs Y5VW): raw.githubusercontent
            # URLs are case-sensitive, so rewrite the id segment to the exact
            # API casing to avoid a 404 thumbnail.
            # keep the EXACT repository file spelling (raw.githubusercontent
            # is case-sensitive: y5vw.png exists, Y5VW.png 404s) — rewrite an
            # API-cased id segment back to the stored tree path's casing
            tail = url.rsplit("/", 1)[-1]
            stem = tail[:-4] if tail.endswith(".png") else tail
            if stem != item_id:
                url = url[: -len(tail)] + f"{stem}.png"
        return url

    async def scan_item(self, item_id: str) -> bool:
        art = self.registry.get(item_id)
        if art is None:
            return
        try:
            raw_lots = await self.client.get_lots(item_id, limit=self.settings.scan_limit)
        except Exception as exc:
            self.metrics.inc("lots_fetch_failed")
            log.warning("lots_fetch_failed", item_id=item_id, error=str(exc))
            return False
        self.metrics.inc("lots_fetched", len(raw_lots))

        lots: list[Lot] = []
        for raw in raw_lots:
            try:
                lot = Lot.from_api(item_id, raw)
            except (ValueError, TypeError, KeyError) as exc:
                log.debug("lot_parse_skipped", item_id=item_id, error=str(exc))
                continue
            # Defensive normalisation: the Stalzone API occasionally omits or
            # mis-parses ptn/qlt extras, which used to collapse every level of
            # an item into one (quality, 0) competitor group (live bug: Магма
            # (+0) got "Следующий лот" 11 999 999 from a Магма (+15)). Buyout
            # prices must always carry their real upgrade level.
            if lot.upgrade <= 0:
                with contextlib.suppress(Exception):
                    title = str(raw.get("title") or "")
                    m = re.search(r"\+\s*(\d{1,2})\b", title)
                    if m and 1 <= int(m.group(1)) <= 15:
                        lot.upgrade = int(m.group(1))
            lots.append(lot)
        self.market_lots[item_id] = lots

        # group market minimums per (quality, upgrade) + all live prices
        market_min: dict[tuple[int, int], float] = {}
        market_group: dict[tuple[int, int], list[float]] = {}
        for lot in lots:
            key = (lot.quality, lot.upgrade)
            if lot.price <= 0:
                continue
            market_group.setdefault(key, []).append(lot.price)
            if key not in market_min or lot.price < market_min[key]:
                market_min[key] = lot.price

        window_days = self.seasons.history_window_days(item_id)
        adapt_weight = self.seasons.adapt_weight(item_id)
        seasonal = self.seasons.is_seasonal(item_id)

        async with self.db.session() as session:
            history = HistoryRepository(
                session,
                rows_per_item=self.settings.history_rows_per_item,
                cheapest_only=self.settings.history_cheapest_only,
            )
            snap_rows = [
                {
                    "quality": q,
                    "upgrade": u,
                    "min_price": p,
                    "lots_count": sum(
                        1 for lot_ in lots if (lot_.quality, lot_.upgrade) == (q, u)
                    ),
                }
                for (q, u), p in market_min.items()
            ]
            snap_sig = tuple(
                sorted((r["quality"], r["upgrade"], float(r["min_price"]), int(r["lots_count"])) for r in snap_rows)
            )
            if self._market_snap_sig.get(item_id) != snap_sig:
                await MarketRepository(session).replace_for_item(item_id, snap_rows)
                self._market_snap_sig[item_id] = snap_sig

            avg_cache = await history.get_price_cache(
                item_id, window_days=window_days, fast_adapt_weight=adapt_weight
            )
            raw_samples = await history.sample_sizes(item_id)
            samples: dict[tuple[int, int], int] = {
                key: raw_samples.get(key, 0) for key in set(list(avg_cache) + list(market_min))
            }
            below_min = sum(1 for key in market_min if samples.get(key, 0) < self.settings.min_sample_size)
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
            all_sigs = {lot.signature for lot in lots} | {lot.content_signature for lot in lots}
            claimed = await sent_repo.sent_set(all_sigs)
            sent_sigs: set[str] = {lot.signature for lot in lots if lot.signature in claimed}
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
        if seasonal:
            invalidated.clear()  # seasonal mode uses its own rules

        ctx = ScanContext(
            artifact=art,
            fee=self.settings.fee,
            fee_pct=self.settings.fee_pct,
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
            threshold_provider=self.registry.threshold_for,
        )

        ordered_lots = sorted(
            lots,
            key=lambda l: (RARITY_PRIORITY.get(int(l.quality), 99), float(l.price)),
        )
        for lot in ordered_lots:
            if not all(f.check(lot, ctx) for f in self.filters):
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
            try:
                await self._on_profitable(lot, ctx, is_mid=lot.upgrade not in art.upgrades)
            except Exception:
                log.exception("on_profitable_failed", item_id=item_id, signature=lot.signature)

        await self._check_dip_buy(item_id, lots)
        return True

    async def _on_profitable(self, lot: Lot, ctx: ScanContext, is_mid: bool) -> None:
        avg = ctx.avg(lot.quality, lot.upgrade)
        market_min = ctx.market_min.get((lot.quality, lot.upgrade))
        others = sorted(
            lot_.price
            for lot_ in self.market_lots.get(lot.item_id, [])
            if (lot_.quality, lot_.upgrade) == (lot.quality, lot.upgrade) and lot_.price > 0
        )
        next_price = others[1] if len(others) > 1 else None
        # stock (+0) average of the same quality: reference for +1..+14 lots
        base_avg_price = ctx.avg(lot.quality, 0) if lot.upgrade > 0 else None

        async with self.db.session() as session:
            sent_repo = SentLotsRepository(session, cooldown_min=self.settings.notify_cooldown_min)
            claimed_lot = await sent_repo.try_claim(lot.signature, lot.item_id, lot.price)
            if not claimed_lot:
                return
            if lot.content_signature != lot.signature:
                claimed_content = await sent_repo.try_claim(
                    lot.content_signature, lot.item_id, lot.price
                )
                if not claimed_content:
                    await sent_repo.release(lot.signature)
                    return
            db_records_count = ctx.samples.get((lot.quality, lot.upgrade), 0)

        try:

            icon_url = self.resolve_icon_url(lot.item_id, getattr(ctx.artifact, "icon_category", None) or getattr(ctx.artifact, "category", None))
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
            card_avg = avg
            card = {
                "card": True,
                "title": LOT_CARD_TITLE,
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
                ),
                "footer": footer_text(db_records_count, datetime.now(UTC)),
            }
            event = NotificationEvent(
                event_type=event_type,
                item_id=lot.item_id,
                title=f"{'Промежуточная заточка' if is_mid else LOT_CARD_TITLE}",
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
                },
                lot_signature=lot.signature,
            )
            self.metrics.inc("mid_level_hits" if is_mid else "lots_profitable")
            await self.bus.publish(event)

            if self.notifiers:
                discord = next((n for n in self.notifiers if isinstance(n, DiscordNotifier)), None)
                if discord is not None:
                    embed = discord.build_embed(
                        lot,
                        item_name=item_name,
                        avg_price=card_avg,
                        next_price=next_price,
                        market_min=market_min,
                        icon_url=icon_url,
                        db_records_count=db_records_count,
                        has_chart=chart_png is not None,
                        detected_at=event.detected_at,
                        base_avg_price=base_avg_price,
                    )
                    await discord.enqueue(lot.signature, embed, event.detected_at, chart_png)
                for notifier in self.notifiers:
                    if notifier is discord:
                        continue
                    renderable = notifier.render_event(event, item_name=item_name)
                    await notifier.enqueue(lot.signature, renderable, event.detected_at, chart_png)
        except BaseException:
            with contextlib.suppress(Exception):
                async with self.db.session() as rel_session:
                    await SentLotsRepository(
                        rel_session, cooldown_min=self.settings.notify_cooldown_min
                    ).release(lot.signature, lot.content_signature)
            raise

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
            async with self.db.session() as session:
                history = HistoryRepository(
                    session, rows_per_item=self.settings.history_rows_per_item
                )
                try:
                    points = await history.sale_points(lot.item_id, lot.quality, lot.upgrade, days=30)
                except AttributeError:  # pragma: no cover - defensive for stubs
                    points = []
                if not points:
                    daily = await history.daily_avg(lot.item_id, lot.quality, lot.upgrade, days=30)
                    points = [(d, p, v) for d, p, v in daily]
            buckets = aggregate_price_buckets(points)
            if len(buckets) < MIN_CHART_BUCKETS:
                return None
            title = self.chart_title(
                item_name or self.item_display_name(lot.item_id) or lot.item_id,
                lot.quality,
                lot.upgrade,
            )
            async with _CHART_SEMAPHORE:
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
                self.metrics.inc("seasonal_events")
                await self.bus.publish(event)
                name = self.item_display_name(item_id)
                for notifier in self.notifiers:
                    enqueue_key = event.lot_signature or f"dip:{item_id}:{quality}:{upgrade}"
                    renderable = notifier.render_event(event, item_name=name)
                    await notifier.enqueue(enqueue_key, renderable, event.detected_at)
