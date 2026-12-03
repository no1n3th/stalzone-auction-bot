"""Background workers: config reload, history sync, meta/season monitors, retention, OOM."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
from collections.abc import Set as ABSet
from typing import Any

import structlog

from analytics import meta as meta_engine
from analytics.meta import MetaThresholds
from api.client import cgroup_memory_limit_bytes, cgroup_memory_usage_bytes
from database.repositories.history import HistoryRepository
from database.repositories.misc import DLQRepository, SentLotsRepository
from models.events import NotificationEvent
from scanner.providers import HistoryMetaProvider

log = structlog.get_logger(__name__)


async def interruptible_sleep(seconds: float, stop: asyncio.Event) -> None:
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def config_reload_worker(container: Any, stop: asyncio.Event) -> None:
    """Hot reload of artifacts.yaml / seasons.yaml on mtime change."""
    while not stop.is_set():
        try:
            if container.artifacts.maybe_reload():
                log.info("artifacts_config_reloaded", count=len(container.artifacts))
                container.scheduler.rebuild()
            if container.seasons_registry.maybe_reload():
                log.info("seasons_config_reloaded")
        except Exception as exc:
            log.error("config_reload_failed", error=str(exc))
        await interruptible_sleep(container.settings.config_reload_interval_sec, stop)


async def history_sync_worker(container: Any, stop: asyncio.Event) -> None:
    """Periodically pull sales history for tracked items into the ring buffer."""
    settings = container.settings
    from models.lot import parse_ptn

    while not stop.is_set():
        for item_id in container.artifacts.ids():
            if stop.is_set():
                break
            rl = getattr(container, "rate_limiter", None)
            if (
                rl is not None
                and hasattr(rl, "has_headroom")
                and not rl.has_headroom(reserve=100.0)
            ):
                await interruptible_sleep(2.0, stop)
                if stop.is_set():
                    break
            try:
                raw = await container.client.get_history(
                    item_id, limit=max(200, settings.history_rows_per_item)
                )
                rows = []
                for entry in raw:
                    extra = entry.get("additional") or {}
                    # STRICT ptn parsing: stock rows carry no ptn at all (or
                    # exactly 0); a non-numeric / out-of-range value marks the
                    # record as foreign garbage. Such rows are DROPPED here —
                    # never silently coerced to +0, which used to pollute the
                    # stock (+0) sale history with somebody else's prices.
                    upgrade = parse_ptn(extra["ptn"] if "ptn" in extra else entry.get("upgrade"))
                    if upgrade is None:
                        log.debug(
                            "history_row_ptn_invalid_dropped",
                            item_id=item_id,
                            ptn=extra.get("ptn", entry.get("upgrade")),
                        )
                        continue
                    raw_time = entry.get("time") or entry.get("created_at")
                    created_at = None
                    if isinstance(raw_time, str) and raw_time:
                        from datetime import datetime

                        with contextlib.suppress(ValueError):
                            created_at = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
                    if created_at is None:
                        if getattr(container, "metrics", None) is not None:
                            container.metrics.inc("history_rows_no_time_dropped")
                        continue
                    raw_price = float(entry.get("price", 0) or 0)
                    if not math.isfinite(raw_price) or raw_price <= 0 or raw_price > 10_000_000_000:
                        continue
                    rows.append(
                        {
                            "item_id": item_id,
                            "quality": int(extra.get("qlt", entry.get("quality", 0)) or 0),
                            "upgrade": upgrade,
                            "price": raw_price,
                            "amount": max(1, int(entry.get("amount", 1) or 1)),
                            "source": "history",
                            "created_at": created_at,
                        }
                    )
                if rows:
                    async with container.db.session() as session:
                        from sqlalchemy import select

                        from database.orm import AuctionHistoryRow

                        repo = HistoryRepository(
                            session,
                            rows_per_item=settings.history_rows_per_item,
                            cheapest_only=settings.history_cheapest_only,
                        )
                        existing = set(
                            (
                                await session.execute(
                                    select(
                                        AuctionHistoryRow.quality,
                                        AuctionHistoryRow.upgrade,
                                        AuctionHistoryRow.price,
                                        AuctionHistoryRow.created_at,
                                    ).where(AuctionHistoryRow.item_id == item_id)
                                )
                            ).all()
                        )
                        fresh_rows = []
                        for r in rows:
                            if r.get("created_at") is None:
                                container.metrics.inc("history_rows_no_time_dropped")
                                continue
                            if (
                                r["quality"],
                                r["upgrade"],
                                r["price"],
                                r["created_at"],
                            ) not in existing:
                                fresh_rows.append(r)
                        if fresh_rows:
                            await repo.bulk_insert(fresh_rows)
                            container.metrics.inc("history_rows", len(fresh_rows))
            except Exception as exc:
                log.warning("history_sync_failed", item_id=item_id, error=str(exc))
            await interruptible_sleep(0.3, stop)
        await interruptible_sleep(settings.history_sync_interval_sec, stop)


class _ConfigSeasonStateStore:
    """SeasonStateStore over the meta_state table (shared k/v storage)."""

    def __init__(self, db: Any) -> None:
        self.db = db

    async def get(self, key: str) -> str | None:
        from database.repositories.misc import MetaStateRepository

        async with self.db.session() as session:
            return await MetaStateRepository(session).get(key)

    async def set(self, key: str, value: str) -> None:
        from database.repositories.misc import MetaStateRepository

        async with self.db.session() as session:
            await MetaStateRepository(session).set(key, value)

    async def delete(self, key: str) -> None:
        from database.repositories.misc import MetaStateRepository

        async with self.db.session() as session:
            await MetaStateRepository(session).delete(key)

    async def keys_with_prefix(self, prefix: str) -> ABSet[str]:
        from database.repositories.misc import MetaStateRepository

        async with self.db.session() as session:
            return await MetaStateRepository(session).invalidated_keys(prefix)


async def _publish_events(container: Any, events: list[NotificationEvent]) -> None:
    """Persist to the bus, then fan out to every active notifier channel."""
    from database.repositories.misc import NotificationsRepository
    from utils.fanout import publish_and_fanout

    db = getattr(container, "db", None)
    for event in events:
        if db is not None and event.item_id:
            async with db.session() as session:
                if (
                    await NotificationsRepository(session).count_since(
                        event.event_type.value, event.item_id, minutes=180
                    )
                    > 0
                ):
                    continue
        name = container.item_names.get(event.item_id, event.item_id)
        await publish_and_fanout(container.bus, container.notifiers, event, item_name=name)


async def meta_monitor_worker(container: Any, stop: asyncio.Event) -> None:
    settings = container.settings
    if not getattr(settings, "meta_monitor_enabled", False):
        return
    thresholds = MetaThresholds(
        dump_drop_pct=settings.dump_drop_pct,
        dump_window_hours=settings.dump_window_hours,
        meta_exit_min_lots=settings.meta_exit_min_lots,
        meta_exit_below_avg_pct=settings.meta_exit_below_avg_pct,
        stabilization_hours=settings.stabilization_hours,
        stabilization_max_spread_pct=settings.stabilization_max_spread_pct,
        meta_enter_window_hours=settings.meta_enter_window_hours,
        meta_enter_surge_pct=settings.meta_enter_surge_pct,
        fast_adapt_weight=settings.fast_adapt_weight,
    )
    provider = HistoryMetaProvider(
        container.db, container.scanner.market_lots, rows_per_item=settings.history_rows_per_item
    )
    store = _ConfigSeasonStateStore(container.db)
    while not stop.is_set():
        for art in container.artifacts.all():
            if stop.is_set():
                break
            seasonal = container.seasons.is_seasonal(art.item_id)
            observed_pairs: set[tuple[int, int]] = set()
            for lot in container.scanner.market_lots.get(art.item_id) or []:
                if lot.quality >= art.effective_min_quality:
                    observed_pairs.add((lot.quality, lot.upgrade))
            for upg in art.upgrades:
                for qlt in range(art.effective_min_quality, 6):
                    observed_pairs.add((qlt, upg))
            for quality, upgrade in sorted(observed_pairs):
                if (
                    await provider.window_count(
                        art.item_id, quality, upgrade, hours=thresholds.dump_window_hours
                    )
                    <= 0
                ):
                    continue
                if True:
                    try:
                        if seasonal:
                            # dump on seasonal item -> separate 'seasonal drop' type
                            dump = await meta_engine.check_dump(
                                provider, thresholds, art.item_id, quality, upgrade
                            )
                            if dump is not None:
                                event = container.seasons.seasonal_drop_event(
                                    art.item_id,
                                    quality,
                                    upgrade,
                                    dump.fields.get("drop_pct", 0.0),
                                )
                                if event is not None and getattr(
                                    container.settings, "season_notifications_enabled", False
                                ):
                                    container.metrics.inc("seasonal_events")
                                    await _publish_events(container, [event])
                            await meta_engine.check_stabilization(
                                provider, store, thresholds, art.item_id, quality, upgrade
                            )
                            enter = await meta_engine.check_meta_enter(
                                provider, thresholds, art.item_id, quality, upgrade
                            )
                            if enter is not None and getattr(
                                container.settings, "meta_monitor_enabled", False
                            ):
                                container.metrics.inc("meta_events")
                                await _publish_events(container, [enter])
                        else:
                            events = await meta_engine.evaluate_group(
                                provider,
                                store,
                                thresholds,
                                art.item_id,
                                quality,
                                upgrade,
                                suppress_meta=False,
                            )
                            if events:
                                container.metrics.inc("meta_events", len(events))
                                await _publish_events(container, events)
                    except Exception as exc:
                        log.warning(
                            "meta_check_failed",
                            item_id=art.item_id,
                            quality=quality,
                            upgrade=upgrade,
                            error=str(exc),
                        )
        await interruptible_sleep(settings.meta_check_interval_sec, stop)


async def season_monitor_worker(container: Any, stop: asyncio.Event) -> None:
    if not getattr(container.settings, "season_notifications_enabled", False):
        return
    store = _ConfigSeasonStateStore(container.db)
    while not stop.is_set():
        try:
            events = await container.seasons.check_transitions(
                store, item_names=container.item_names
            )
            if events:
                container.metrics.inc("seasonal_events", len(events))
                await _publish_events(container, events)
        except Exception as exc:
            log.warning("season_monitor_failed", error=str(exc))
        await interruptible_sleep(container.settings.season_check_interval_sec, stop)


async def retention_worker(container: Any, stop: asyncio.Event) -> None:
    """Daily rollup + prune raw history beyond retention (aligned with ring buffer)."""
    settings = container.settings
    while not stop.is_set():
        try:
            async with container.db.session() as session:
                repo = HistoryRepository(
                    session,
                    rows_per_item=settings.history_rows_per_item,
                    cheapest_only=settings.history_cheapest_only,
                )
                rolled = await repo.rollup_daily()
                pruned = await repo.prune_older_than(settings.history_retention_days)
                sent_repo = SentLotsRepository(session, cooldown_min=settings.notify_cooldown_min)
                await sent_repo.cleanup(48)
                await DLQRepository(session).cleanup_done(48)
            log.info("retention_done", rolled=rolled, pruned=pruned)
        except Exception as exc:
            log.warning("retention_failed", error=str(exc))
        await interruptible_sleep(3600.0, stop)


async def oom_monitor_worker(container: Any, stop: asyncio.Event) -> None:
    """Watchdog: warn when the process is within OOM_WATCHDOG_MB of the cgroup limit."""
    settings = container.settings
    while not stop.is_set():
        try:
            limit = cgroup_memory_limit_bytes()
            usage = cgroup_memory_usage_bytes()
            if limit and usage:
                headroom_mb = (limit - usage) / (1024 * 1024)
                container.metrics.set_gauge("memory_headroom_mb", headroom_mb)
                if headroom_mb < settings.oom_watchdog_mb:
                    log.error(
                        "oom_watchdog_low_memory",
                        headroom_mb=round(headroom_mb, 1),
                        limit_mb=round(limit / (1024 * 1024), 1),
                    )
        except Exception as exc:
            log.debug("oom_check_failed", error=str(exc))
        await interruptible_sleep(settings.oom_check_interval_sec, stop)


def _artefact_sub_category(icon_path: str) -> str | None:
    """Extract ``{sub}`` from a tree path ``global/icons/artefact/{sub}/{id}.png``."""
    from utils.notify_card import ARTEFACT_ICON_DIR, ARTEFACT_SUBCATEGORIES

    text = str(icon_path or "")
    if not text:
        return None
    marker = f"{ARTEFACT_ICON_DIR}/"
    idx = text.find(marker)
    if idx < 0:
        return None
    rel = text[idx + len(marker) :]
    parts = [p for p in rel.split("/") if p]
    if len(parts) != 2 or not parts[1].lower().endswith(".png"):
        return None
    sub = parts[0].lower()
    return sub if sub in ARTEFACT_SUBCATEGORIES else None


def _hydrate_registry_icon_categories(container: Any, full_db: dict[str, Any]) -> None:
    """Sync registry ``icon_category`` with the exact GitHub tree folders.

    For every artefact whose items-db entry carries a real
    ``global/icons/artefact/{sub}/{id}.png`` path (from the synced tree),
    update its ``icon_category`` on the live ArtifactRegistry so all 104
    tracked artefacts point at their precise icon folder — never the
    default ``other_arts`` guess. Best-effort: any failure is swallowed and
    the config-declared category stays in effect.
    """
    registry = getattr(container, "artifacts", None)
    if registry is None or not full_db:
        return
    try:
        by_lower = {str(iid).lower(): meta for iid, meta in full_db.items()}
        updated = 0
        for art in list(registry.all()):
            meta = full_db.get(art.item_id) or by_lower.get(str(art.item_id).lower())
            if not isinstance(meta, dict):
                continue
            sub = _artefact_sub_category(
                str(meta.get("icon_path") or "") or str(meta.get("icon_url") or "")
            )
            if not sub or getattr(art, "icon_category", None) == sub:
                continue
            # ArtifactConfig is frozen: replace the entry in the registry map
            new_art = art.model_copy(update={"icon_category": sub})
            items = None
            for attr in ("_by_id", "_items"):
                candidate = getattr(registry, attr, None)
                if isinstance(candidate, dict):
                    items = candidate
                    break
            if items is not None and art.item_id in items:
                items[art.item_id] = new_art
                updated += 1
        if updated:
            log.info("registry_icon_categories_hydrated", count=updated)
    except Exception as exc:
        log.debug("icon_category_hydration_failed", error=str(exc))


async def items_db_worker(container: Any, stop: asyncio.Event) -> None:
    """Periodic stalzone-database refresh + hot-reload of new items.

    Runs every ``items_sync_interval_sec`` seconds. Uses ETag/If-None-Match so
    an unchanged repository short-circuits with HTTP 304 (zero downloads).
    When brand-new item ids appear and ``auto_track_new_items`` is enabled,
    they are injected into the live ArtifactRegistry / scheduler / scanner
    without restarting the app. On any GitHub failure it falls back to the
    existing local ``data/items_db.json`` cache.
    """
    settings = container.settings
    path = settings.resolve_path(settings.items_db_path)

    def _hydrate() -> None:
        from api.client import load_items_db_cache, load_items_db_full

        # MUTATE the shared dicts in place (never rebind): DiscordNotifier /
        # TelegramNotifier keep a reference to ``container.item_names`` and a
        # fresh dict assignment would silently detach them (live bug: season
        # cards rendered raw ids because notifiers saw the stale empty map).
        names = container.item_names
        if not isinstance(names, dict):  # defensive: legacy rebinding
            names = {}
            container.item_names = names
        names.clear()
        names.update(load_items_db_cache(path))

        icons = container.item_icons
        if not isinstance(icons, dict):
            icons = {}
            container.item_icons = icons
        full = load_items_db_full(path)
        icons.clear()
        icons.update(
            {
                iid: (str(meta.get("icon_path") or "") or str(meta.get("icon_url") or ""))
                for iid, meta in full.items()
                if meta.get("icon_path") or meta.get("icon_url")
            }
        )
        # Hydrate icon_category on the registry from the GitHub tree paths
        # (global/icons/artefact/{sub}/{id}.png): when the sync delivered an
        # exact artefact icon path for an item, its real sub-category folder
        # overrides the config default so all 104 artefacts resolve their
        # precise icon URL even before/without a per-item tree match.
        _hydrate_registry_icon_categories(container, full)
        scanner = getattr(container, "scanner", None)
        if scanner is not None:
            scanner.item_names = container.item_names
            scanner.item_icons = container.item_icons

    async def _sync_once() -> tuple[int, list[str]]:
        result = await container.client.sync_items_db(path)
        if isinstance(result, tuple):
            count, new_ids = result
        else:  # defensive: legacy int return
            count, new_ids = int(result), []
        _hydrate()
        log.info("items_db_refreshed", count=count, new=len(new_ids))
        if new_ids and settings.auto_track_new_items:
            _hot_register_new_items(container, new_ids)
        return count, new_ids

    # --- eager first hydration: icons (Discord thumbnail / Telegram photo)
    # must work from the very first minute of the live run, not only after
    # the first items_sync_interval_sec sleep. If the local cache already
    # carries icon paths for every tracked item, hydrate from it instantly;
    # otherwise pull the stalzone-database tree from GitHub right away.
    try:
        if path.exists():
            _hydrate()
        tracked: set[str] = set()
        registry = getattr(container, "artifacts", None)
        if registry is not None:
            with contextlib.suppress(Exception):
                tracked = {art.item_id for art in registry.all()}
        missing = [iid for iid in tracked if not container.item_icons.get(iid)]
        if not path.exists() or missing:
            await _sync_once()
    except Exception as exc:
        log.warning("items_db_startup_sync_failed", error=str(exc))

    while not stop.is_set():
        try:
            await _sync_once()
        except Exception as exc:
            log.warning("items_db_refresh_failed", error=str(exc))
        await interruptible_sleep(max(60, settings.items_sync_interval_sec), stop)


def _hot_register_new_items(container: Any, new_ids: list[str]) -> None:
    """Dynamically add newly discovered artefact items to the running scanner."""
    registry = getattr(container, "artifacts", None)
    if registry is None:
        return
    import re

    from api.client import load_items_db_full
    from config.artifacts import ArtifactConfig

    settings = getattr(container, "settings", None)
    full: dict[str, dict[str, Any]] = {}
    if settings is not None:
        with contextlib.suppress(Exception):
            full = load_items_db_full(settings.resolve_path(settings.items_db_path))

    added: list[str] = []
    for item_id in new_ids:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", item_id):
            continue
        meta = full.get(item_id) or {}
        category = str(meta.get("category") or "")
        if "artefact" not in category.split("/"):
            continue
        name = container.item_names.get(item_id, item_id) if container.item_names else item_id
        art = ArtifactConfig(item_id=item_id, name=str(name), category="illiquid")
        if registry.add(art):
            added.append(item_id)
    if not added:
        return
    scheduler = getattr(container, "scheduler", None)
    if scheduler is not None:
        for art in registry.all():
            if art.item_id in set(added):
                with contextlib.suppress(Exception):
                    scheduler.add(art)
    scanner = getattr(container, "scanner", None)
    if scanner is not None:
        if hasattr(scanner, "invalidate_caches"):
            scanner.invalidate_caches()
    log.info("new_items_hot_tracked", count=len(added), items=added[:20])


MAX_DLQ_ATTEMPTS = 10


async def dlq_replay_worker(container: Any, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            if container.notifiers:
                async with container.db.session() as session:
                    repo = DLQRepository(session)
                    due = await repo.due(limit=10)
                for row in due:
                    if row.attempts >= MAX_DLQ_ATTEMPTS:
                        log.error(
                            "dlq_poison_abandoned",
                            id=row.id,
                            channel=row.channel,
                            attempts=row.attempts,
                        )
                        async with container.db.session() as session:
                            await DLQRepository(session).mark_done(row.id)
                        continue
                    payload = row.payload
                    notifier = next(
                        (n for n in container.notifiers if n.channel == row.channel), None
                    )
                    if notifier is None:
                        continue
                    sent, _failed = await notifier.replay_dlq([json.loads(payload)])
                    async with container.db.session() as session:
                        repo = DLQRepository(session)
                        if sent:
                            await repo.mark_done(row.id)
                        else:
                            await repo.mark_retry(row.id, backoff_sec=60.0 * (row.attempts + 1))
        except Exception as exc:
            log.warning("dlq_replay_failed", error=str(exc))
        await interruptible_sleep(120.0, stop)
