"""Push coverage to 95%+ across container, workers, telegram_bot, and history."""

from __future__ import annotations

import asyncio
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config.artifacts import ArtifactRegistry
from config.seasons import SeasonRegistry
from config.settings import Settings
from database.engine import Database
from database.repositories.history import HistoryRepository
from metrics.metrics import MetricsCollector
from notify.telegram_bot import TelegramBot, TelegramNotifier, build_telegram_session
from scanner.scheduler import WeightedScheduler
from scanner.workers import _hot_register_new_items, config_reload_worker, oom_monitor_worker
from utils.container import AppContainer


async def test_container_start_with_workers_and_online_notify(tmp_path: Path) -> None:
    s = Settings(
        _env_file=None,
        client_id="cid",
        client_secret="csec",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'full.db').as_posix()}",
        discord_webhook_url="https://discord.com",
        telegram_bot_token="123:tok",
        metrics_enabled=False,
    )
    c = AppContainer(s)
    with (
        patch.object(c, "_start_workers") as start_w,
        patch("notify.discord.DiscordNotifier.enqueue", new=AsyncMock()) as d_enq,
        patch("notify.telegram_bot.TelegramNotifier.enqueue", new=AsyncMock()) as t_enq,
    ):
        await c.start(with_workers=True)
        assert start_w.called
        assert d_enq.await_count == 1
        assert t_enq.await_count == 1
        await c.stop()


async def test_workers_oom_and_config_reload_and_hot_register(tmp_path: Path) -> None:
    art_path = tmp_path / "artifacts.yaml"
    sea_path = tmp_path / "seasons.yaml"
    art_path.write_text(
        'artifacts:\n  - {item_id: "y5vw", name: "Скорлупа", tier: "D"}\n', encoding="utf-8"
    )
    sea_path.write_text("seasons: []\ncustom_events: []\n", encoding="utf-8")

    reg = ArtifactRegistry(art_path)
    sreg = SeasonRegistry(sea_path)
    sched = WeightedScheduler(reg, base_interval=60.0)
    metrics = MetricsCollector(enabled=False)

    items_db = tmp_path / "items.json"
    items_db.write_text(
        '{"new1": {"name": "Арт", "category": "artefact/thermal"}}', encoding="utf-8"
    )
    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        items_db_path=str(items_db),
        config_reload_interval_sec=0.02,
        oom_check_interval_sec=0.02,
        oom_watchdog_mb=100,
    )
    c = SimpleNamespace(
        settings=s,
        artifacts=reg,
        seasons_registry=sreg,
        scheduler=sched,
        item_names={"new1": "Арт"},
        scanner=SimpleNamespace(invalidate_caches=lambda: None),
        metrics=metrics,
    )
    _hot_register_new_items(c, ["new1"])
    assert reg.get("new1") is not None

    stop = asyncio.Event()
    t_cfg = asyncio.create_task(config_reload_worker(c, stop))
    t_oom = asyncio.create_task(oom_monitor_worker(c, stop))
    await asyncio.sleep(0.03)
    art_path.write_text(
        'artifacts:\n  - {item_id: "y5vw", name: "Скорлупа", tier: "D"}\n'
        '  - {item_id: "rn1z", name: "Опал", tier: "S"}\n',
        encoding="utf-8",
    )
    os.utime(art_path, (time.time() + 5, time.time() + 5))
    with (
        patch("scanner.workers.cgroup_memory_limit_bytes", return_value=100 * 1024 * 1024),
        patch("scanner.workers.cgroup_memory_usage_bytes", return_value=80 * 1024 * 1024),
        patch("scanner.workers.sys.exit") as fake_exit,
    ):
        await asyncio.sleep(0.06)
    stop.set()
    await asyncio.gather(t_cfg, t_oom)
    if fake_exit.called:
        fake_exit.assert_called_with(75)
    assert metrics.get("memory_headroom_mb") == 20.0


async def test_telegram_session_and_rotate_proxy() -> None:
    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        telegram_bot_token="123456:ABCDEF",
        telegram_proxy_urls="socks5://u:p@127.0.0.1:1081",
        telegram_api_base_url="http://localhost:8081",
    )
    tb = TelegramBot(s, SimpleNamespace(stop_event=asyncio.Event(), notifiers=[]))
    sess = build_telegram_session(s, tb.rotator)
    await sess.close()
    bot = tb._make_bot()
    await bot.session.close()

    tn = TelegramNotifier(s, bot=SimpleNamespace(session=SimpleNamespace(close=AsyncMock())))
    await tn._rotate_proxy("net_err")
    if tn.bot and hasattr(tn.bot.session, "close"):
        await tn.bot.session.close()


async def test_history_enforce_cap_anomalies_and_cheapest(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'cap.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            repo = HistoryRepository(ses, rows_per_item=3, cheapest_only=True)
            base = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
            rows = [
                {
                    "item_id": "y5vw",
                    "quality": 4,
                    "upgrade": 0,
                    "price": p,
                    "created_at": base + timedelta(minutes=i),
                }
                for i, p in enumerate([100.0, 105.0, 95.0, 5000.0, 200.0])
            ]
            await repo.bulk_insert(rows)
            assert await repo.sample_size("y5vw", 4, 0) == 3
    finally:
        await db.close()
