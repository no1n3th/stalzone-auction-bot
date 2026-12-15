"""Dependency injection container: wires DB, registries, client, scanner, notifiers."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from collections.abc import Callable, Coroutine
from typing import Any

import aiohttp
import structlog

from analytics.analytics import AnalyticsEngine
from analytics.seasonality import SeasonEngine
from api.client import StalzoneClient, load_items_db_cache, load_items_db_full
from config.artifacts import ArtifactRegistry
from config.seasons import SeasonRegistry
from config.settings import Settings
from database.engine import Database
from database.repositories.misc import DLQRepository
from metrics.metrics import MetricsCollector
from notify.base import BaseNotifier
from notify.discord import DiscordNotifier
from notify.feed import NotificationBus
from notify.telegram_bot import TelegramBot, TelegramNotifier
from scanner import workers
from scanner.engine import AuctionScanner
from scanner.providers import HistoryPreseasonAvgProvider
from scanner.scheduler import WeightedScheduler, scheduler_loop
from utils.circuit_breaker import CircuitBreaker
from utils.rate_limiter import TokenBucket

log = structlog.get_logger(__name__)


class AppContainer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.metrics = MetricsCollector(enabled=settings.metrics_enabled)
        self.db = Database(
            settings.database_url,
            run_migrations=settings.run_migrations_on_start,
            settings=settings,
            metrics=self.metrics,
        )
        self.stop_event = asyncio.Event()
        self.started_at: float = time.time()
        self.session: aiohttp.ClientSession | None = None
        self.client: StalzoneClient | None = None
        #: active notification channels (discord and/or telegram)
        self.notifiers: list[BaseNotifier] = []
        self.bus: NotificationBus | None = None
        self.scanner: AuctionScanner | None = None
        self.scheduler: WeightedScheduler | None = None
        self.analytics: AnalyticsEngine | None = None
        self.seasons: SeasonEngine | None = None
        self.artifacts: ArtifactRegistry | None = None
        self.seasons_registry: SeasonRegistry | None = None
        self.rate_limiter: TokenBucket | None = None
        self.item_names: dict[str, str] = {}
        #: item_id -> EXBO icon URL (resolved from the local items DB tree)
        self.item_icons: dict[str, str] = {}
        self.telegram_bot: TelegramBot | None = None
        self.worker_tasks: list[asyncio.Task[None]] = []
        self._metrics_runner: Any = None
        self._metrics_port: int = 0
        self._dlq_factory: Any = None
        self._started_ok: bool = False

    async def start(self, with_workers: bool = True) -> None:
        from utils.logging_config import read_last_shutdown_info

        startup_info = read_last_shutdown_info() if with_workers else {}
        s = self.settings
        s.validate_api_credentials()
        from utils.notify_card import set_default_timezone

        set_default_timezone(s.timezone)
        await self.db.connect()
        await self._load_persisted_metrics()
        from database.repositories.misc import SentLotsRepository

        async with self.db.session(write=True) as session:
            # DB-24: startup releases ALL unconfirmed claims regardless of age —
            # a fast restart must not keep last-minute claims suppressed for a
            # full cooldown.  The separate age-based sweep (older_than_sec > 0)
            # is kept for runtime use; confirmed claims are never touched.
            await SentLotsRepository(
                session, cooldown_min=s.notify_cooldown_min
            ).release_unconfirmed(older_than_sec=0)
        self.started_at = time.time()

        self.artifacts = ArtifactRegistry(s.resolve_path(s.artifacts_config_path))
        dyn_path = s.resolve_path(
            getattr(s, "dynamic_artifacts_path", "data/dynamic_artifacts.json")
        )
        self.artifacts.load_dynamic(dyn_path)
        self.seasons_registry = SeasonRegistry(s.resolve_path(s.seasons_config_path))
        self.seasons = SeasonEngine(
            self.seasons_registry,
            prewarn_days=s.season_prewarn_days,
            seasonal_window_days=s.seasonal_history_window_days,
            dip_buy_pct=s.season_dip_buy_pct,
            fast_adapt_weight=s.fast_adapt_weight,
        )
        full_items_db = load_items_db_full(s.resolve_path(s.items_db_path))
        self.item_names = {
            iid: str(m.get("name") or iid) for iid, m in full_items_db.items()
        } or load_items_db_cache(s.resolve_path(s.items_db_path))
        self.item_icons = {
            iid: (str(meta.get("icon_path") or "") or str(meta.get("icon_url") or ""))
            for iid, meta in load_items_db_full(s.resolve_path(s.items_db_path)).items()
            if meta.get("icon_path") or meta.get("icon_url")
        }

        timeout = aiohttp.ClientTimeout(total=s.api_timeout_sec)
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(family=socket.AF_INET), timeout=timeout, trust_env=False
        )
        self.rate_limiter = TokenBucket(
            capacity=s.rate_limit_capacity,
            refill_rate=s.rate_limit_capacity / s.rate_limit_window_sec,
        )
        breaker = CircuitBreaker(
            "stalzone_api", failure_threshold=5, recovery_timeout=30.0, min_distinct_keys=3
        )
        self.client = StalzoneClient(s, self.session, self.rate_limiter, breaker)

        self.bus = NotificationBus(self.db)

        async def dlq_factory(payload: dict[str, Any]) -> None:
            channel = str(payload.get("channel", "unknown"))
            # Persist only the JSON-serialisable part; large chart bytes are
            # not replayable from a Text column and would bloat the DB.
            entry = {k: v for k, v in payload.items() if k not in ("channel", "chart_png")}
            async with self.db.session(write=True) as session:
                await DLQRepository(session).add(channel, entry)

        self._dlq_factory = dlq_factory
        assert self.session is not None
        if s.discord_webhooks:
            self.notifiers.append(
                DiscordNotifier(s, self.session, dlq_factory=dlq_factory, metrics=self.metrics)
            )
        if s.telegram_bot_token.get_secret_value():
            notifier = TelegramNotifier(
                s,
                bot=None,
                dlq_factory=dlq_factory,
                subscribers_provider=self._telegram_subscribers,
                bot_provider=lambda: (
                    self.telegram_bot.bot if self.telegram_bot is not None else None
                ),
                db=self.db,
                metrics=self.metrics,
            )
            self.notifiers.append(notifier)
        else:
            log.info("telegram_disabled_no_bot_token")

        if self.db.session_factory is not None:
            self.analytics = AnalyticsEngine(self.db.session_factory)

        preseason = HistoryPreseasonAvgProvider(
            self.db,
            rows_per_item=s.history_rows_per_item,
            use_robust_windows=s.analytics_use_robust_windows,
        )
        self.scanner = AuctionScanner(
            settings=s,
            db=self.db,
            client=self.client,
            registry=self.artifacts,
            seasons=self.seasons,
            bus=self.bus,
            notifiers=self.notifiers,
            metrics=self.metrics,
            preseason_provider=preseason,
        )
        self.scanner.item_names = self.item_names
        self.scanner.item_icons = self.item_icons
        # season/lot notifications resolve raw item ids to RU names via the
        # same items DB cache (empty DB -> safe fallback to the raw id)
        for n_item in self.notifiers:
            if hasattr(n_item, "item_names"):
                n_item.item_names = self.item_names
        self.scheduler = WeightedScheduler(
            self.artifacts,
            base_interval=s.liquid_interval_sec,
            illiquid_mult=s.illiquid_interval_multiplier,
            illiquid_default_weight=s.illiquid_default_weight,
            hot_poll_interval_sec=s.hot_poll_interval_sec,
            settings=s,
            seasons=self.seasons,
        )

        if s.telegram_bot_token.get_secret_value():
            self.telegram_bot = TelegramBot(s, self)

        if with_workers:
            from models.events import EventType, NotificationEvent

            info = startup_info
            log.info(
                "bot_started",
                started_at=info["started_at"],
                last_seen=info["last_seen"],
                downtime=info["downtime"],
                previous_exit=info["reason"],
            )
            from scanner.scheduler import _touch_heartbeat

            _touch_heartbeat()
            self._start_workers()
            title_online = "🟢 Бот запущен и онлайн"
            card = {
                "card": True,
                "title": title_online,
                "color": "#2ECC71",
                "icon_url": None,
                "fields": [
                    {"name": "Время запуска", "value": info["started_at"], "inline": True},
                    {"name": "Был онлайн до", "value": info["last_seen"], "inline": True},
                    {"name": "Время простоя", "value": info["downtime"], "inline": True},
                    {"name": "Причина прошлого выхода", "value": info["reason"], "inline": False},
                ],
                "footer": f"Мониторинг аукциона • Онлайн • {info['started_at']}",
            }
            online_event = NotificationEvent(
                event_type=EventType.BOT_ONLINE,
                item_id="system",
                title=title_online,
                fields={"card": card},
            )
            sig = f"bot_online:{online_event.detected_at.isoformat()}"
            for n_item in self.notifiers:
                try:
                    renderable = n_item.render_event(online_event)
                    await n_item.enqueue(sig, renderable, online_event.detected_at, skip_dlq=True)
                except Exception as exc:
                    log.warning(
                        "online_notify_failed",
                        channel=getattr(n_item, "channel", "?"),
                        error=str(exc),
                    )
        if s.metrics_enabled and getattr(s, "metrics_http_enabled", True):
            await self._start_metrics_http()
        self._started_ok = True

    async def _telegram_subscribers(self) -> list[int]:
        """Fetch subscribed chat ids from the DB (used by TelegramNotifier)."""
        from database.repositories.telegram import TelegramSubscriberRepository

        async with self.db.session() as session:
            return await TelegramSubscriberRepository(session).list_chat_ids()

    def _start_workers(self) -> None:
        s = self.settings
        sched = self.scheduler
        scan = self.scanner
        assert sched is not None and self.rate_limiter is not None
        assert scan is not None

        async def acquire_budget() -> bool:
            assert self.rate_limiter is not None
            ok = self.rate_limiter.has_headroom(
                reserve=float(getattr(s, "scan_budget_reserve", 20.0))
            )
            if not ok:
                self.metrics.inc("scheduler_deferred")
            return ok

        async def _supervise(name: str, factory: Callable[[], Coroutine[Any, Any, Any]]) -> None:
            delay = 1.0
            while not self.stop_event.is_set():
                try:
                    await factory()
                    if self.stop_event.is_set():
                        return
                    raise RuntimeError(f"worker '{name}' exited unexpectedly")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.metrics.inc(f"worker_crash_{name}")
                    log.exception("worker_crashed_restarting", worker=name, delay=delay)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
                    delay = min(delay * 2.0, 60.0)

        factories = [
            (
                "scheduler",
                lambda: scheduler_loop(
                    sched,
                    acquire_budget,
                    scan.scan_item,
                    batch_size=s.scan_batch_size,
                    stop_event=self.stop_event,
                    scan_timeout=float(s.api_timeout_sec) * (int(s.api_max_retries) + 1) + 10.0,
                    shutdown_timeout=min(10.0, max(2.0, float(s.shutdown_grace_sec) * 0.25)),
                ),
            ),
            ("config_reload", lambda: workers.config_reload_worker(self, self.stop_event)),
            ("history_sync", lambda: workers.history_sync_worker(self, self.stop_event)),
            *(
                [("fresh_lots", lambda: workers.fresh_lots_worker(self, self.stop_event))]
                if getattr(s, "fresh_48h_enabled", True)
                else []
            ),
            *(
                [("meta_monitor", lambda: workers.meta_monitor_worker(self, self.stop_event))]
                if getattr(s, "meta_monitor_enabled", False)
                else []
            ),
            *(
                [("season_monitor", lambda: workers.season_monitor_worker(self, self.stop_event))]
                if getattr(s, "season_notifications_enabled", False)
                else []
            ),
            ("retention", lambda: workers.retention_worker(self, self.stop_event)),
            ("oom_monitor", lambda: workers.oom_monitor_worker(self, self.stop_event)),
            ("items_db", lambda: workers.items_db_worker(self, self.stop_event)),
            ("dlq_replay", lambda: workers.dlq_replay_worker(self, self.stop_event)),
            ("metrics_persist", lambda: self._metrics_persist_loop()),
        ]
        tg_bot = self.telegram_bot
        if tg_bot is not None:
            factories.append(("telegram_bot", lambda: tg_bot.run_forever()))
        for n_item in self.notifiers:
            factories.append(
                (f"{n_item.channel}_sender", lambda n=n_item: n.run_sender(self.stop_event))  # type: ignore[misc]
            )
        self.worker_tasks = [
            asyncio.create_task(_supervise(name, fn), name=name) for name, fn in factories
        ]

    async def _drain_or_cancel(self, tasks: list[asyncio.Task[Any]], timeout: float) -> None:
        if not tasks:
            return
        _done, pending = await asyncio.wait(tasks, timeout=timeout)
        for task in pending:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    @staticmethod
    def _format_uptime(seconds: float) -> str:
        total = max(0, int(seconds))
        days, rem = divmod(total, 86400)
        hours, rem = divmod(rem, 3600)
        mins, secs = divmod(rem, 60)
        parts: list[str] = []
        if days:
            parts.append(f"{days}\u0434")
        if hours or days:
            parts.append(f"{hours}\u0447")
        if mins or hours or days:
            parts.append(f"{mins}\u043c")
        parts.append(f"{secs}\u0441")
        return " ".join(parts)

    async def _announce_offline(self) -> None:
        if not self.notifiers:
            return
        from datetime import UTC, datetime, tzinfo
        from zoneinfo import ZoneInfo

        from models.events import EventType, NotificationEvent

        now = datetime.now(UTC)
        tz_name = str(getattr(self.settings, "timezone", "Europe/Moscow") or "Europe/Moscow")
        tz: tzinfo
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = UTC
        local_ts = now.astimezone(tz).strftime("%d.%m.%Y %H:%M:%S")
        uptime_str = self._format_uptime(time.time() - self.started_at)
        title_offline = "\U0001f534 \u0411\u043e\u0442 \u043e\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d"
        card = {
            "card": True,
            "title": title_offline,
            "color": "#E74C3C",
            "fields": [
                {
                    "name": "\u0412\u0440\u0435\u043c\u044f \u043e\u0441\u0442\u0430\u043d\u043e\u0432\u043a\u0438",
                    "value": local_ts,
                    "inline": True,
                },
                {
                    "name": "\u0410\u043f\u0442\u0430\u0439\u043c",
                    "value": uptime_str,
                    "inline": True,
                },
                {
                    "name": "\u041f\u0440\u0438\u0447\u0438\u043d\u0430",
                    "value": "\u041f\u043b\u0430\u043d\u043e\u0432\u0430\u044f \u043e\u0441\u0442\u0430\u043d\u043e\u0432\u043a\u0430 (SIGTERM/SIGINT)",
                    "inline": False,
                },
            ],
            "footer": f"\u041c\u043e\u043d\u0438\u0442\u043e\u0440\u0438\u043d\u0433 \u0430\u0443\u043a\u0446\u0438\u043e\u043d\u0430 \u2022 \u041e\u0444\u0444\u043b\u0430\u0439\u043d \u2022 {local_ts}",
        }
        offline_event = NotificationEvent(
            event_type=EventType.BOT_OFFLINE,
            item_id="system",
            title=title_offline,
            fields={"card": card},
            detected_at=now,
        )
        sig = f"bot_offline:{offline_event.detected_at.isoformat()}"
        for n_item in self.notifiers:
            with contextlib.suppress(Exception):
                renderable = n_item.render_event(offline_event)
                await asyncio.wait_for(
                    n_item.enqueue(sig, renderable, offline_event.detected_at, skip_dlq=True),
                    timeout=1.5,
                )

    async def stop(self) -> None:
        announced = False
        if self._started_ok:
            log.info("bot_stopped", reason="graceful_shutdown")
            await self._announce_offline()
            announced = True
        else:
            log.warning("bot_start_failed", reason="startup_aborted")
        self.stop_event.set()
        scanners = [t for t in self.worker_tasks if t.get_name() == "scheduler"]
        senders = [t for t in self.worker_tasks if t.get_name().endswith("_sender")]
        others = [t for t in self.worker_tasks if t not in scanners and t not in senders]
        grace = max(5.0, float(getattr(self.settings, "shutdown_grace_sec", 45.0)))
        t_stop0 = time.monotonic()
        if announced and senders:
            deadline_off = time.monotonic() + min(5.0, grace * 0.2)
            while time.monotonic() < deadline_off and any(
                not n.queue.empty() for n in self.notifiers
            ):
                await asyncio.sleep(0.05)
        await self._drain_or_cancel(scanners, timeout=min(10.0, grace * 0.25))
        if self.scanner is not None and hasattr(self.scanner, "drain"):
            with contextlib.suppress(Exception):
                await self.scanner.drain(timeout=min(5.0, grace * 0.15))
        await self._drain_or_cancel(others, timeout=min(5.0, grace * 0.15))
        rem_sender = max(2.0, grace - (time.monotonic() - t_stop0) - 2.0)
        await self._drain_or_cancel(senders, timeout=min(15.0, rem_sender))
        if self._dlq_factory is not None:
            for n in self.notifiers:
                while not n.queue.empty():
                    payload = n.queue.get_nowait()
                    if payload.get("skip_dlq"):
                        continue
                    entry = {
                        k: v
                        for k, v in payload.items()
                        if k not in ("channel", "chart_png", "skip_dlq")
                    }
                    entry["channel"] = n.channel
                    with contextlib.suppress(Exception):
                        await self._dlq_factory(entry)
        if self.telegram_bot is not None:
            await self.telegram_bot.stop()
            await self.telegram_bot._close_bot_session()
            self.telegram_bot = None
        for n_item in self.notifiers:
            aclose = getattr(n_item, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(Exception):
                    await aclose()
        if self.session is not None:
            await self.session.close()
        if self._metrics_runner is not None:
            with contextlib.suppress(Exception):
                await self._metrics_runner.cleanup()
            self._metrics_runner = None
        await self._save_persisted_metrics()
        await self.db.close()
        log.info("container_stopped")

    async def _load_persisted_metrics(self) -> None:
        from database.repositories.misc import MetaStateRepository
        from utils.dbsession import read_session

        with contextlib.suppress(Exception):
            async with read_session(self.db) as session:
                repo = MetaStateRepository(session)
                keys = await repo.invalidated_keys(prefix="metric:")
                saved: dict[str, float] = {}
                for k in keys:
                    raw = await repo.get(k)
                    if raw is not None:
                        with contextlib.suppress(ValueError):
                            saved[k.split(":", 1)[1]] = float(raw)
                if saved:
                    self.metrics.restore_counters(saved)

    async def _save_persisted_metrics(self) -> None:
        from database.repositories.misc import MetaStateRepository
        from utils.dbsession import write_session

        if self.db.engine is None:
            return
        with contextlib.suppress(Exception):
            snapshot = self.metrics.export_counters()
            async with write_session(self.db) as session:
                repo = MetaStateRepository(session)
                for name, val in snapshot.items():
                    if val > 0:
                        await repo.set(f"metric:{name}", str(int(val) if val.is_integer() else val))

    async def _metrics_persist_loop(self) -> None:
        while not self.stop_event.is_set():
            await workers.interruptible_sleep(30.0, self.stop_event)
            await self._save_persisted_metrics()

    def _refresh_runtime_gauges(self) -> None:
        for n in self.notifiers:
            self.metrics.set_gauge(f"notify_queue_{n.channel}", float(n.queue_size))
        if self.rate_limiter is not None:
            self.metrics.set_gauge("rate_tokens_available", float(self.rate_limiter.available))
        if self.client is not None and self.client.breaker is not None:
            self.metrics.set_gauge("breaker_state", float(int(self.client.breaker.state)))
        if self.scheduler is not None:
            self.metrics.set_gauge("scheduler_deferred_count", float(self.scheduler.deferred_count))

    async def _start_metrics_http(self) -> None:
        from aiohttp import web

        from scanner import scheduler as sched_mod

        async def _handle_metrics(_req: web.Request) -> web.Response:
            self._refresh_runtime_gauges()
            return web.Response(
                body=self.metrics.render(),
                content_type="text/plain",
                charset="utf-8",
            )

        async def _handle_healthz(_req: web.Request) -> web.Response:
            db_ok = self.db.engine is not None
            last_scan = getattr(sched_mod, "LAST_SUCCESSFUL_SCAN_TS", 0.0)
            fresh = last_scan == 0.0 or (time.time() - last_scan) < 600.0
            status = 200 if (db_ok and fresh) else 503
            return web.json_response(
                {"ok": status == 200, "db": db_ok, "scan_fresh": fresh}, status=status
            )

        app = web.Application()
        app.router.add_get("/metrics", _handle_metrics)
        app.router.add_get("/healthz", _handle_healthz)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        host = getattr(self.settings, "metrics_http_host", "127.0.0.1")
        port = int(getattr(self.settings, "metrics_http_port", 9100))
        site = web.TCPSite(runner, host=host, port=port)
        await site.start()
        self._metrics_runner = runner
        sockets = getattr(getattr(site, "_server", None), "sockets", None) or []
        self._metrics_port = int(sockets[0].getsockname()[1]) if sockets else port
        log.info("metrics_http_started", host=host, port=self._metrics_port)
