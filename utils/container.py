"""Dependency injection container: wires DB, registries, client, scanner, web."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import aiohttp
import structlog
import uvicorn

from analytics.analytics import AnalyticsEngine
from analytics.seasonality import SeasonEngine
from api.client import StalcraftClient, load_items_db_cache
from api.discord import DiscordNotifier
from config.artifacts import ArtifactRegistry
from config.seasons import SeasonRegistry
from config.settings import Settings
from database.engine import Database
from database.repositories.misc import DLQRepository
from deals.engine import DealsEngine
from metrics.metrics import MetricsCollector
from notify.feed import NotificationBus
from scanner import workers
from scanner.engine import AuctionScanner
from scanner.providers import HistoryPreseasonAvgProvider
from scanner.scheduler import WeightedScheduler, scheduler_loop
from utils.circuit_breaker import CircuitBreaker
from utils.rate_limiter import TokenBucket
from web.app import create_app

log = structlog.get_logger(__name__)


class AppContainer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db = Database(settings.database_url)
        self.metrics = MetricsCollector(enabled=settings.metrics_enabled)
        self.stop_event = asyncio.Event()
        self.session: aiohttp.ClientSession | None = None
        self.client: StalcraftClient | None = None
        self.notifier: DiscordNotifier | None = None
        self.bus: NotificationBus | None = None
        self.scanner: AuctionScanner | None = None
        self.scheduler: WeightedScheduler | None = None
        self.analytics: AnalyticsEngine | None = None
        self.deals_engine: DealsEngine | None = None
        self.seasons: SeasonEngine | None = None
        self.artifacts: ArtifactRegistry | None = None
        self.seasons_registry: SeasonRegistry | None = None
        self.rate_limiter: TokenBucket | None = None
        self.item_names: dict[str, str] = {}
        self.web_task: asyncio.Task[None] | None = None
        self.worker_tasks: list[asyncio.Task[None]] = []

    async def start(self, with_workers: bool = True, with_web: bool = True) -> None:
        s = self.settings
        await self.db.connect()

        self.artifacts = ArtifactRegistry(s.resolve_path(s.artifacts_config_path))
        self.seasons_registry = SeasonRegistry(s.resolve_path(s.seasons_config_path))
        self.seasons = SeasonEngine(
            self.seasons_registry,
            prewarn_days=s.season_prewarn_days,
            seasonal_window_days=s.seasonal_history_window_days,
            dip_buy_pct=s.season_dip_buy_pct,
            fast_adapt_weight=s.fast_adapt_weight,
        )
        self.item_names = load_items_db_cache(s.resolve_path(s.items_db_path))

        timeout = aiohttp.ClientTimeout(total=s.api_timeout_sec)
        self.session = aiohttp.ClientSession(timeout=timeout)
        self.rate_limiter = TokenBucket(
            capacity=s.rate_limit_capacity,
            refill_rate=s.rate_limit_capacity / s.rate_limit_window_sec,
        )
        breaker = CircuitBreaker("stalcraft_api", failure_threshold=5, recovery_timeout=30.0)
        self.client = StalcraftClient(s, self.session, self.rate_limiter, breaker)

        self.bus = NotificationBus(self.db, ws_queue_size=s.ws_feed_queue_size)

        async def dlq_factory(payload: dict[str, Any]) -> None:
            async with self.db.session() as session:
                await DLQRepository(session).add("discord", payload)

        if s.discord_webhooks:
            self.notifier = DiscordNotifier(s, self.session, dlq_factory=dlq_factory)

        if self.db.session_factory is not None:
            self.analytics = AnalyticsEngine(self.db.session_factory)
        self.deals_engine = DealsEngine(self.db, fee=s.fee)

        preseason = HistoryPreseasonAvgProvider(self.db, rows_per_item=s.history_rows_per_item)
        self.scanner = AuctionScanner(
            settings=s,
            db=self.db,
            client=self.client,
            registry=self.artifacts,
            seasons=self.seasons,
            bus=self.bus,
            notifier=self.notifier,
            metrics=self.metrics,
            preseason_provider=preseason,
        )
        self.scheduler = WeightedScheduler(
            self.artifacts,
            base_interval=s.liquid_interval_sec,
            illiquid_mult=s.illiquid_interval_multiplier,
            illiquid_default_weight=s.illiquid_default_weight,
        )

        if with_web:
            app = create_app(self)
            config = uvicorn.Config(
                app,
                host=s.web_host,
                port=s.web_port,
                log_level=s.log_level.lower(),
                access_log=False,
            )
            server = uvicorn.Server(config)
            self.web_task = asyncio.create_task(server.serve(), name="uvicorn")

        if with_workers:
            self._start_workers()

    def _start_workers(self) -> None:
        s = self.settings
        assert self.scheduler is not None and self.rate_limiter is not None
        assert self.scanner is not None

        async def acquire_budget() -> bool:
            assert self.rate_limiter is not None
            ok = await self.rate_limiter.try_acquire()
            if not ok:
                self.metrics.inc("scheduler_deferred")
            return ok

        tasks = [
            (
                "scheduler",
                scheduler_loop(
                    self.scheduler,
                    acquire_budget,
                    self.scanner.scan_item,
                    batch_size=s.scan_batch_size,
                    stop_event=self.stop_event,
                ),
            ),
            ("config_reload", workers.config_reload_worker(self, self.stop_event)),
            ("history_sync", workers.history_sync_worker(self, self.stop_event)),
            ("meta_monitor", workers.meta_monitor_worker(self, self.stop_event)),
            ("season_monitor", workers.season_monitor_worker(self, self.stop_event)),
            ("retention", workers.retention_worker(self, self.stop_event)),
            ("oom_monitor", workers.oom_monitor_worker(self, self.stop_event)),
            ("items_db", workers.items_db_worker(self, self.stop_event)),
            ("dlq_replay", workers.dlq_replay_worker(self, self.stop_event)),
        ]
        if self.notifier is not None:
            tasks.append(("discord_sender", self.notifier.run_sender(self.stop_event)))
        self.worker_tasks = [asyncio.create_task(coro, name=name) for name, coro in tasks]

    async def stop(self) -> None:
        self.stop_event.set()
        for task in self.worker_tasks:
            task.cancel()
        for task in self.worker_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self.web_task is not None:
            self.web_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.web_task
        if self.session is not None:
            await self.session.close()
        await self.db.close()
        log.info("container_stopped")
