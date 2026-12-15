"""Background workers: config reload, history sync, meta/season monitors, retention, OOM."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import sys
from collections.abc import Set as ABSet
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from analytics import meta as meta_engine
from analytics.meta import MetaThresholds
from api.client import cgroup_memory_limit_bytes, cgroup_memory_usage_bytes
from database.repositories.history import HistoryRepository
from database.repositories.misc import (
    DLQRepository,
    MetaStateRepository,
    NotificationsRepository,
    SentLotsRepository,
)
from models.events import NotificationEvent
from scanner.providers import HistoryMetaProvider
from utils.dbsession import read_session, write_session
from utils.logging_config import mask_text

log = structlog.get_logger(__name__)


async def interruptible_sleep(seconds: float, stop: asyncio.Event) -> None:
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def config_reload_worker(container: Any, stop: asyncio.Event) -> None:
    """Hot reload of artifacts.yaml / seasons.yaml / .env on mtime change."""
    import os
    from pathlib import Path

    from config.settings import Settings

    env_path = Path(".env")
    last_env_mtime = os.path.getmtime(env_path) if env_path.exists() else -1.0
    while not stop.is_set():
        try:
            reloaded_any = False
            if container.artifacts.maybe_reload():
                log.info("artifacts_config_reloaded", count=len(container.artifacts))
                container.scheduler.rebuild()
                reloaded_any = True
            if container.seasons_registry.maybe_reload():
                log.info("seasons_config_reloaded")
                reloaded_any = True
            if env_path.exists() and os.path.getmtime(env_path) != last_env_mtime:
                last_env_mtime = os.path.getmtime(env_path)
                new_s = Settings()
                for fn in Settings.model_fields:
                    if hasattr(container.settings, fn):
                        object.__setattr__(container.settings, fn, getattr(new_s, fn))
                log.info("env_config_reloaded")
                reloaded_any = True
            if reloaded_any:
                scanner = getattr(container, "scanner", None)
                if scanner is not None and hasattr(scanner, "invalidate_all"):
                    scanner.invalidate_all()
        except Exception as exc:
            log.error("config_reload_failed", error=str(exc))
        await interruptible_sleep(container.settings.config_reload_interval_sec, stop)


def _parse_history_entries(
    container: Any, item_id: str, raw: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    from models.lot import parse_ptn

    rows: list[dict[str, Any]] = []
    for entry in raw:
        extra = entry.get("additional") or {}
        upgrade = parse_ptn(extra["ptn"] if "ptn" in extra else entry.get("upgrade"))
        if upgrade is None:
            continue
        raw_time = entry.get("time") or entry.get("created_at")
        created_at = None
        if isinstance(raw_time, str) and raw_time:
            with contextlib.suppress(ValueError):
                created_at = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        if created_at is None:
            if getattr(container, "metrics", None) is not None:
                container.metrics.inc("history_rows_no_time_dropped")
            continue
        raw_price = float(entry.get("price", 0) or 0)
        if not math.isfinite(raw_price) or raw_price <= 0 or raw_price > 10_000_000_000:
            continue
        amount = max(1, int(entry.get("amount", 1) or 1))
        if amount > 1:
            if getattr(container, "metrics", None) is not None:
                container.metrics.inc("history_rows_stacked_seen")
            log.warning("history_row_stacked_seen", item_id=item_id, amount=amount)
        rows.append(
            {
                "item_id": item_id,
                "quality": int(extra.get("qlt", entry.get("quality", 0)) or 0),
                "upgrade": upgrade,
                "price": raw_price,
                "amount": amount,
                "source": "history",
                "created_at": created_at,
            }
        )
    return rows


async def history_sync_worker(container: Any, stop: asyncio.Event) -> None:
    import time

    settings = container.settings
    completed_full_sync: set[str] = set()
    last_progress_ts = time.monotonic()

    while not stop.is_set():
        for item_id in container.artifacts.ids():
            if stop.is_set():
                break
            rl = getattr(container, "rate_limiter", None)
            hist_res = float(getattr(settings, "history_budget_reserve", 60.0))
            starve_sec = max(
                60.0, float(getattr(settings, "history_starvation_max_minutes", 15)) * 60.0
            )
            starving = (time.monotonic() - last_progress_ts) >= starve_sec
            while (
                not starving
                and rl is not None
                and hasattr(rl, "has_headroom")
                and not rl.has_headroom(reserve=hist_res)
                and not stop.is_set()
            ):
                await interruptible_sleep(1.0, stop)
                starving = (time.monotonic() - last_progress_ts) >= starve_sec
            if stop.is_set():
                break
            if starving and rl is not None and hasattr(rl, "acquire"):
                await rl.acquire()
            try:
                full_limit = max(200, int(settings.history_rows_per_item))
                first_pass = item_id not in completed_full_sync
                req_limit = full_limit if first_pass else 200
                raw = await container.client.get_history(item_id, limit=req_limit)
                rows = _parse_history_entries(container, item_id, raw)
                need_full_escalation = False
                committed_updates = False
                if rows:
                    async with write_session(container.db) as session:
                        repo = HistoryRepository(
                            session,
                            rows_per_item=settings.history_rows_per_item,
                            cheapest_only=settings.history_cheapest_only,
                            metrics=getattr(container, "metrics", None),
                        )
                        fresh_rows = await repo.filter_new(
                            rows, retention_days=settings.history_retention_days
                        )
                        if (
                            not first_pass
                            and full_limit > 200
                            and len(raw) >= 200
                            and len(fresh_rows) >= int(len(raw) * 0.9)
                        ):
                            need_full_escalation = True
                        if fresh_rows:
                            inserted, evicted = await repo.bulk_insert_net(fresh_rows)
                            committed_updates = inserted > 0 or evicted > 0
                            net = max(0, inserted - evicted)
                            if net > 0 and getattr(container, "metrics", None) is not None:
                                container.metrics.inc("history_rows", net)
                if need_full_escalation:
                    raw_full = await container.client.get_history(item_id, limit=full_limit)
                    rows_full = _parse_history_entries(container, item_id, raw_full)
                    if rows_full:
                        async with write_session(container.db) as session2:
                            repo2 = HistoryRepository(
                                session2,
                                rows_per_item=settings.history_rows_per_item,
                                cheapest_only=settings.history_cheapest_only,
                                metrics=getattr(container, "metrics", None),
                            )
                            fresh_full = await repo2.filter_new(
                                rows_full, retention_days=settings.history_retention_days
                            )
                            if fresh_full:
                                ins2, ev2 = await repo2.bulk_insert_net(fresh_full)
                                committed_updates = committed_updates or ins2 > 0 or ev2 > 0
                                net2 = max(0, ins2 - ev2)
                                if net2 > 0 and getattr(container, "metrics", None) is not None:
                                    container.metrics.inc("history_rows", net2)
                if committed_updates:
                    scanner = getattr(container, "scanner", None)
                    if scanner is not None and hasattr(scanner, "invalidate"):
                        scanner.invalidate(item_id)
                completed_full_sync.add(item_id)
                last_progress_ts = time.monotonic()
            except Exception as exc:
                log.warning("history_sync_failed", item_id=item_id, error=str(exc))
            await interruptible_sleep(0.3, stop)
        await interruptible_sleep(settings.history_sync_interval_sec, stop)


class _ConfigSeasonStateStore:
    """SeasonStateStore over the meta_state table (shared k/v storage)."""

    def __init__(self, db: Any) -> None:
        self.db = db

    async def get(self, key: str) -> str | None:
        async with self.db.session() as session:
            return await MetaStateRepository(session).get(key)

    async def set(self, key: str, value: str) -> None:
        async with write_session(self.db) as session:
            await MetaStateRepository(session).set(key, value)

    async def delete(self, key: str) -> None:
        async with write_session(self.db) as session:
            await MetaStateRepository(session).delete(key)

    async def keys_with_prefix(self, prefix: str) -> ABSet[str]:
        async with self.db.session() as session:
            return await MetaStateRepository(session).invalidated_keys(prefix)


def _meta_cooldown_key(event: NotificationEvent) -> str:
    fields = event.fields if isinstance(event.fields, dict) else {}
    quality = int(fields.get("quality", 0) or 0)
    upgrade = int(fields.get("upgrade", 0) or 0)
    return f"notify:{event.event_type.value}:{event.item_id}:{quality}:{upgrade}"


async def _meta_cooldown_allow(db: Any, event: NotificationEvent, cooldown_min: int) -> bool:
    if db is None or not event.item_id or cooldown_min <= 0:
        return True
    key = _meta_cooldown_key(event)
    async with read_session(db) as session:
        raw_ts = await MetaStateRepository(session).get(key)
    if not raw_ts:
        return True
    try:
        last_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=UTC)
    except ValueError:
        return True
    return datetime.now(UTC) - last_dt >= timedelta(minutes=cooldown_min)


async def _meta_cooldown_stamp(db: Any, event: NotificationEvent) -> None:
    if db is None or not event.item_id:
        return
    key = _meta_cooldown_key(event)
    async with write_session(db) as session:
        await MetaStateRepository(session).set(key, datetime.now(UTC).isoformat())


async def _publish_events(container: Any, events: list[NotificationEvent]) -> None:
    """Persist to the bus, then fan out to every active notifier channel (per-tier cooldown A1)."""
    from utils.fanout import publish_and_fanout

    db = getattr(container, "db", None)
    settings = getattr(container, "settings", None)
    cooldown_min = int(getattr(settings, "meta_notify_cooldown_min", 180))
    for event in events:
        if not await _meta_cooldown_allow(db, event, cooldown_min):
            continue
        metrics = getattr(container, "metrics", None)
        if metrics is not None and hasattr(metrics, "inc"):
            m_name = (
                "seasonal_events" if event.event_type.value.startswith("season") else "meta_events"
            )
            metrics.inc(m_name)
        name = container.item_names.get(event.item_id, event.item_id)
        await publish_and_fanout(container.bus, container.notifiers, event, item_name=name)
        await _meta_cooldown_stamp(db, event)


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
        nerf_crash_drop_pct=float(getattr(settings, "nerf_crash_drop_pct", 35.0)),
    )

    def _max_snapshot_age(item_id: str) -> float:
        sched = getattr(container, "scheduler", None)
        if sched is not None and hasattr(sched, "effective_interval"):
            return max(60.0, float(sched.effective_interval(item_id)) * 2.0)
        return max(
            120.0,
            float(settings.liquid_interval_sec)
            * float(settings.illiquid_interval_multiplier)
            * 2.0,
        )

    provider = HistoryMetaProvider(
        container.db,
        container.scanner.market_lots,
        rows_per_item=settings.history_rows_per_item,
        use_robust_windows=getattr(settings, "analytics_use_robust_windows", False),
        market_lots_ts=getattr(container.scanner, "_market_lots_ts", None),
        max_age_sec=_max_snapshot_age,
    )
    store = _ConfigSeasonStateStore(container.db)
    while not stop.is_set():
        for art in container.artifacts.all():
            if stop.is_set():
                break
            seasonal = container.seasons.is_seasonal(art.item_id)
            async with container.db.session() as session:
                db_tiers = await HistoryRepository(
                    session, rows_per_item=settings.history_rows_per_item
                ).sample_sizes(art.item_id)
            observed_pairs: set[tuple[int, int]] = set(db_tiers.keys())
            for lot in container.scanner.market_lots.get(art.item_id) or []:
                if lot.quality >= art.effective_min_quality:
                    observed_pairs.add((lot.quality, lot.upgrade))
            for quality, upgrade in sorted(observed_pairs):
                try:
                    if seasonal:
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
                                await _publish_events(container, [event])
                        exit_ev = await meta_engine.check_meta_exit(
                            provider, store, thresholds, art.item_id, quality, upgrade
                        )
                        if exit_ev is not None and getattr(
                            container.settings, "meta_monitor_enabled", False
                        ):
                            await _publish_events(container, [exit_ev])
                        await meta_engine.check_stabilization(
                            provider, store, thresholds, art.item_id, quality, upgrade
                        )
                        enter = await meta_engine.check_meta_enter(
                            provider, thresholds, art.item_id, quality, upgrade
                        )
                        if enter is not None and getattr(
                            container.settings, "meta_monitor_enabled", False
                        ):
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
                await _publish_events(container, events)
        except Exception as exc:
            log.warning("season_monitor_failed", error=str(exc))
        await interruptible_sleep(container.settings.season_check_interval_sec, stop)


async def retention_worker(container: Any, stop: asyncio.Event) -> None:
    """Prune old history, sent_lots, notifications and DLQ in separate short transactions."""
    settings = container.settings
    while not stop.is_set():
        try:
            pruned = 0
            while True:
                async with write_session(container.db) as session:
                    repo = HistoryRepository(
                        session,
                        rows_per_item=settings.history_rows_per_item,
                        cheapest_only=settings.history_cheapest_only,
                    )
                    batch_del = await repo.prune_older_than_once(
                        settings.history_retention_days, batch_size=1000
                    )
                pruned += batch_del
                if batch_del < 1000:
                    break
                await asyncio.sleep(0)

            sent_hours = max(
                48, math.ceil(int(getattr(settings, "notify_cooldown_min", 30)) / 60) * 2
            )
            async with write_session(container.db) as session:
                sent_pruned = await SentLotsRepository(
                    session, cooldown_min=settings.notify_cooldown_min
                ).cleanup(sent_hours)

            notif_days = int(getattr(settings, "notifications_retention_days", 30))
            async with write_session(container.db) as session:
                notif_pruned = await NotificationsRepository(session).cleanup(notif_days)

            dead_days = int(getattr(settings, "dlq_dead_retention_days", 14))
            async with write_session(container.db) as session:
                dlq_repo = DLQRepository(session)
                active_ch = [
                    n.channel
                    for n in (getattr(container, "notifiers", None) or [])
                    if getattr(n, "channel", None)
                ]
                orphan_dead = await dlq_repo.prune_orphan_pending(active_ch, older_than_days=7)
                dlq_done_pruned = await dlq_repo.cleanup_done(48)
                dlq_dead_pruned = await dlq_repo.cleanup_dead(dead_days)
                await MetaStateRepository(session).prune_prefix_older_than(
                    "notify:", max(60, int(getattr(settings, "meta_notify_cooldown_min", 180)) * 2)
                )
                from database.repositories.telegram import SubscribeRateLimitRepository

                await SubscribeRateLimitRepository(session).cleanup(900.0)
            if orphan_dead > 0 and getattr(container, "metrics", None) is not None:
                container.metrics.inc("dlq_dead_total", orphan_dead)

            # DB-26/BLIND-12: checkpoint via the Database helper (PASSIVE under the
            # application write lock), never an ad-hoc PRAGMA on a separate connection.
            checkpoint = getattr(container.db, "checkpoint_wal", None)
            if callable(checkpoint):
                with contextlib.suppress(Exception):
                    await checkpoint()

            log.info(
                "retention_done",
                pruned=pruned,
                sent_pruned=sent_pruned,
                notif_pruned=notif_pruned,
                dlq_done_pruned=dlq_done_pruned,
                dlq_dead_pruned=dlq_dead_pruned,
            )
        except Exception as exc:
            log.warning("retention_failed", error=str(exc))
        await interruptible_sleep(3600.0, stop)


async def oom_monitor_worker(container: Any, stop: asyncio.Event) -> None:
    """Watchdog: warn when the process is within OOM_WATCHDOG_MB of the cgroup limit."""
    settings = container.settings
    low_streak = 0
    while not stop.is_set():
        try:
            limit = cgroup_memory_limit_bytes()
            usage = cgroup_memory_usage_bytes()
            if limit and usage:
                headroom_mb = (limit - usage) / (1024 * 1024)
                container.metrics.set_gauge("memory_headroom_mb", headroom_mb)
                if headroom_mb < settings.oom_watchdog_mb:
                    low_streak += 1
                    log.error(
                        "oom_watchdog_low_memory",
                        headroom_mb=round(headroom_mb, 1),
                        limit_mb=round(limit / (1024 * 1024), 1),
                        streak=low_streak,
                    )
                    if low_streak >= 3:
                        log.critical("oom_watchdog_exit", exit_code=75, streak=low_streak)
                        stop.set()
                        sys.exit(75)
                else:
                    low_streak = 0
        except Exception as exc:
            log.debug("oom_check_failed", error=str(exc))
        await interruptible_sleep(settings.oom_check_interval_sec, stop)


def _artefact_sub_category(icon_path: str) -> str | None:
    """Extract ``{sub}`` from a tree path ``global/icons/artefact/{sub}/{id}.png``."""
    from utils.notify_card import ARTEFACT_ICON_DIR, ARTEFACT_SUBCATEGORIES

    text_val = str(icon_path or "")
    if not text_val:
        return None
    marker = f"{ARTEFACT_ICON_DIR}/"
    idx = text_val.find(marker)
    if idx < 0:
        return None
    rel = text_val[idx + len(marker) :]
    parts = [p for p in rel.split("/") if p]
    if len(parts) != 2 or not parts[1].lower().endswith(".png"):
        return None
    sub = parts[0].lower()
    return sub if sub in ARTEFACT_SUBCATEGORIES else None


def _hydrate_registry_icon_categories(container: Any, full_db: dict[str, Any]) -> None:
    """Sync registry ``icon_category`` with the exact GitHub tree folders (N1)."""
    registry = getattr(container, "artifacts", None)
    if registry is None or not full_db:
        return
    try:
        by_lower = {str(iid).lower(): meta for iid, meta in full_db.items()}
        updated = 0
        setter = getattr(registry, "set_icon_category", None)
        for art in list(registry.all()):
            meta = full_db.get(art.item_id) or by_lower.get(str(art.item_id).lower())
            if not isinstance(meta, dict):
                continue
            sub = _artefact_sub_category(
                str(meta.get("icon_path") or "") or str(meta.get("icon_url") or "")
            )
            if not sub or getattr(art, "icon_category", None) == sub:
                continue
            if callable(setter):
                if setter(art.item_id, sub):
                    updated += 1
            else:
                new_art = art.model_copy(update={"icon_category": sub})
                items = getattr(registry, "_by_id", None)
                if isinstance(items, dict) and art.item_id in items:
                    items[art.item_id] = new_art
                    updated += 1
        if updated:
            log.info("registry_icon_categories_hydrated", count=updated)
    except Exception as exc:
        log.debug("icon_category_hydration_failed", error=str(exc))


async def items_db_worker(container: Any, stop: asyncio.Event) -> None:
    """Periodic stalzone-database refresh + hot-reload of new items."""
    settings = container.settings
    path = settings.resolve_path(settings.items_db_path)

    def _hydrate() -> None:
        from api.client import load_items_db_cache, load_items_db_full

        names = container.item_names
        if not isinstance(names, dict):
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
        _hydrate_registry_icon_categories(container, full)
        scanner = getattr(container, "scanner", None)
        if scanner is not None:
            scanner.item_names = container.item_names
            scanner.item_icons = container.item_icons

    async def _sync_once() -> tuple[int, list[str]]:
        result = await container.client.sync_items_db(path)
        if isinstance(result, tuple):
            count, new_ids = result
        else:
            count, new_ids = int(result), []
        _hydrate()
        log.info("items_db_refreshed", count=count, new=len(new_ids))
        if new_ids and settings.auto_track_new_items:
            _hot_register_new_items(container, new_ids)
        return count, new_ids

    did_startup_sync = False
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
            did_startup_sync = True
    except Exception as exc:
        log.warning("items_db_startup_sync_failed", error=str(exc))

    if did_startup_sync:
        await interruptible_sleep(max(60, settings.items_sync_interval_sec), stop)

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
        if not category.startswith("artefact/"):
            continue
        name = container.item_names.get(item_id, item_id) if container.item_names else item_id
        art = ArtifactConfig(item_id=item_id, name=str(name), category="illiquid")
        if registry.add(art):
            added.append(item_id)
    if not added:
        return
    if settings is not None and hasattr(registry, "dump_dynamic"):
        with contextlib.suppress(Exception):
            registry.dump_dynamic(
                settings.resolve_path(
                    getattr(settings, "dynamic_artifacts_path", "data/dynamic_artifacts.json")
                )
            )
    added_set = set(added)
    scheduler = getattr(container, "scheduler", None)
    if scheduler is not None:
        for art in registry.all():
            if art.item_id in added_set:
                with contextlib.suppress(Exception):
                    scheduler.add(art)
    scanner = getattr(container, "scanner", None)
    if scanner is not None and hasattr(scanner, "invalidate_caches"):
        scanner.invalidate_caches()
    log.info("new_items_hot_tracked", count=len(added), items=added[:20])


MAX_DLQ_ATTEMPTS = 10


async def dlq_replay_worker(container: Any, stop: asyncio.Event) -> None:
    settings = getattr(container, "settings", None)
    metrics = getattr(container, "metrics", None)
    lease_sec = int(getattr(settings, "dlq_lease_sec", 300))

    while not stop.is_set():
        try:
            notifiers = list(getattr(container, "notifiers", []) or [])
            if notifiers:
                channels = [n.channel for n in notifiers]
                async with write_session(container.db) as session:
                    repo = DLQRepository(session)
                    due = await repo.due(limit=10, channels=channels, lease_sec=lease_sec)
                    if metrics is not None and hasattr(metrics, "set_gauge"):
                        metrics.set_gauge("dlq_pending", float(await repo.count_pending()))
                        metrics.set_gauge("dlq_dead", float(await repo.count_dead()))

                for row in due:
                    notifier = next((n for n in notifiers if n.channel == row.channel), None)
                    if notifier is None:
                        continue
                    try:
                        if row.attempts >= MAX_DLQ_ATTEMPTS:
                            log.error(
                                "dlq_poison_dead",
                                id=row.id,
                                channel=row.channel,
                                attempts=row.attempts,
                            )
                            async with write_session(container.db) as session:
                                await DLQRepository(session).mark_dead(
                                    row.id, last_error="max_attempts_exceeded"
                                )
                            if metrics is not None and hasattr(metrics, "inc"):
                                metrics.inc("dlq_dead_total")
                            continue

                        parsed_payload = json.loads(row.payload)
                        if not isinstance(parsed_payload, dict):
                            raise ValueError("dlq payload must be a JSON object")

                        raw_exp = parsed_payload.get("end_time")
                        if not raw_exp:
                            for sub_key in ("renderable", "embed"):
                                sub = parsed_payload.get(sub_key)
                                if isinstance(sub, str) and "end_time" in sub:
                                    with contextlib.suppress(ValueError, TypeError):
                                        sub = json.loads(sub)
                                if isinstance(sub, dict) and sub.get("end_time"):
                                    raw_exp = sub.get("end_time")
                                    break
                        if isinstance(raw_exp, str) and raw_exp:
                            try:
                                exp_dt = datetime.fromisoformat(raw_exp.replace("Z", "+00:00"))
                                if exp_dt.tzinfo is None:
                                    exp_dt = exp_dt.replace(tzinfo=UTC)
                                if exp_dt <= datetime.now(UTC):
                                    log.info(
                                        "dlq_expired_lot_dropped",
                                        id=row.id,
                                        channel=row.channel,
                                        end_time=raw_exp,
                                    )
                                    async with write_session(container.db) as session:
                                        await DLQRepository(session).mark_done(row.id)
                                    if metrics is not None and hasattr(metrics, "inc"):
                                        metrics.inc("dlq_expired_dropped")
                                    continue
                            except ValueError:
                                pass

                        max_age_min = float(getattr(settings, "dlq_max_age_min", 30.0))
                        raw_det = parsed_payload.get("detected_at")
                        if max_age_min > 0 and isinstance(raw_det, str) and raw_det:
                            try:
                                det_dt = datetime.fromisoformat(raw_det.replace("Z", "+00:00"))
                                if det_dt.tzinfo is None:
                                    det_dt = det_dt.replace(tzinfo=UTC)
                                age_min = (datetime.now(UTC) - det_dt).total_seconds() / 60.0
                                if age_min > max_age_min:
                                    log.info(
                                        "dlq_stale_lot_dropped",
                                        id=row.id,
                                        channel=row.channel,
                                        age_min=round(age_min, 1),
                                    )
                                    async with write_session(container.db) as session:
                                        await DLQRepository(session).mark_done(row.id)
                                    if metrics is not None and hasattr(metrics, "inc"):
                                        metrics.inc("dlq_expired_dropped")
                                    continue
                            except ValueError:
                                pass

                        sent, _failed = await notifier.replay_dlq([parsed_payload])
                        async with write_session(container.db) as session:
                            repo = DLQRepository(session)
                            if sent:
                                await repo.mark_done(row.id)
                            elif row.attempts + 1 >= MAX_DLQ_ATTEMPTS:
                                await repo.mark_dead(
                                    row.id, last_error="replay_failed_max_attempts"
                                )
                                if metrics is not None and hasattr(metrics, "inc"):
                                    metrics.inc("dlq_dead_total")
                            else:
                                await repo.mark_retry(
                                    row.id,
                                    backoff_sec=60.0 * (row.attempts + 1),
                                    payload=parsed_payload,
                                    last_error=row.last_error or "replay_delivery_failed",
                                )
                    except Exception as row_exc:
                        # DB-25: redact via the full pipeline (live registry + shared
                        # patterns) before the message reaches the repository; idempotent.
                        err_msg = mask_text(f"{type(row_exc).__name__}: {row_exc}")
                        log.warning(
                            "dlq_row_replay_error",
                            id=row.id,
                            channel=row.channel,
                            attempts=row.attempts,
                            error=err_msg,
                        )
                        async with write_session(container.db) as session:
                            repo = DLQRepository(session)
                            if row.attempts + 1 >= MAX_DLQ_ATTEMPTS:
                                await repo.mark_dead(row.id, last_error=err_msg)
                                if metrics is not None and hasattr(metrics, "inc"):
                                    metrics.inc("dlq_dead_total")
                            else:
                                await repo.mark_retry(
                                    row.id,
                                    backoff_sec=60.0 * (row.attempts + 1),
                                    last_error=err_msg,
                                )
        except Exception as exc:
            log.warning("dlq_replay_failed", error=str(exc))
        await interruptible_sleep(120.0, stop)


_MAX_SEEN_FRESH_PER_ITEM = 500


async def fresh_lots_worker(container: Any, stop: asyncio.Event) -> None:
    """Fast-track worker polling newly listed 48h lots for priority tiers & active season."""
    from collections import deque

    from api.client import LotsPage
    from models.lot import Lot

    settings = container.settings
    if not getattr(settings, "fresh_48h_enabled", True):
        return
    seen_sigs: dict[str, deque[str]] = {}
    seen_sets: dict[str, set[str]] = {}

    while not stop.is_set():
        interval = max(0.5, float(getattr(settings, "fresh_48h_interval_sec", 3.0)))
        if not getattr(settings, "fresh_48h_enabled", True):
            await interruptible_sleep(interval, stop)
            continue
        registry = getattr(container, "artifacts", None)
        scanner = getattr(container, "scanner", None)
        client = getattr(container, "client", None)
        if registry is None or scanner is None or client is None:
            await interruptible_sleep(interval, stop)
            continue

        fast_tiers = getattr(settings, "fresh_48h_tier_set", {"S"})
        allowed_tiers = getattr(settings, "allowed_tier_set", {"S", "A", "B", "C", "D"})
        seasons = getattr(container, "seasons", None)
        target_ids: list[str] = []
        for art in registry.all():
            if art.tier not in allowed_tiers:
                continue
            is_seas = bool(seasons is not None and seasons.is_seasonal(art.item_id))
            if art.tier in fast_tiers or is_seas:
                target_ids.append(art.item_id)

        rl = getattr(container, "rate_limiter", None)
        reserve = float(getattr(settings, "scan_budget_reserve", 20.0))
        for item_id in target_ids:
            if stop.is_set():
                break
            if (
                rl is not None
                and hasattr(rl, "has_headroom")
                and not rl.has_headroom(reserve=reserve)
            ):
                break
            try:
                page = await client.get_lots(item_id, limit=50, sort="time_created", order="desc")
                raw_lots = (
                    list(page.lots)
                    if isinstance(page, LotsPage) or hasattr(page, "lots")
                    else list(page)
                )
            except Exception as exc:
                log.debug("fresh_48h_fetch_failed", item_id=item_id, error=str(exc))
                continue

            q = seen_sigs.setdefault(item_id, deque())
            s_set = seen_sets.setdefault(item_id, set())
            unseen_pairs: list[tuple[str, dict[str, Any]]] = []
            batch_sigs: set[str] = set()
            for raw in raw_lots:
                try:
                    lot = Lot.from_api(item_id, raw)
                except (ValueError, TypeError, KeyError):
                    continue
                sig = lot.signature
                if sig in s_set or sig in batch_sigs:
                    continue
                batch_sigs.add(sig)
                unseen_pairs.append((sig, raw))

            if unseen_pairs:
                try:
                    await scanner.evaluate_fresh_lots(item_id, [raw for _, raw in unseen_pairs])
                except Exception as exc:
                    log.warning("fresh_48h_eval_failed", item_id=item_id, error=str(exc))
                else:
                    for sig, _ in unseen_pairs:
                        if len(q) >= _MAX_SEEN_FRESH_PER_ITEM:
                            evicted = q.popleft()
                            s_set.discard(evicted)
                        q.append(sig)
                        s_set.add(sig)

        await interruptible_sleep(interval, stop)
