"""Targeted tests pushing coverage to 95%+ for workers.py, telegram_bot.py, and engine.py."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.types import Chat, User

from analytics.seasonality import SeasonEngine
from config.artifacts import ArtifactRegistry
from config.seasons import SeasonRegistry
from config.settings import Settings
from database.engine import Database
from database.repositories.history import HistoryRepository
from database.repositories.misc import DLQRepository
from metrics.metrics import MetricsCollector
from models.lot import Lot
from notify.feed import NotificationBus
from notify.telegram_bot import TelegramBot, TelegramNotifier, build_dispatcher
from scanner.engine import AuctionScanner
from scanner.workers import dlq_replay_worker, meta_monitor_worker


async def test_telegram_commands_no_db_and_rate_limit() -> None:
    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        telegram_chat_ids="42",
        telegram_subscribe_secret="sec",
    )
    dp = build_dispatcher(s, SimpleNamespace(db=None, notifiers=[], artifacts=None))
    handlers = {h.callback.__name__: h.callback for h in dp.message.handlers}
    replies: list[str] = []

    def make_msg(cid: int):
        return SimpleNamespace(
            chat=Chat(id=cid, type="private"),
            from_user=User(id=cid, is_bot=False, first_name="U"),
            answer=lambda txt, **_kw: replies.append(txt) or asyncio.sleep(0),
            delete=lambda: asyncio.sleep(0),
        )

    await handlers["cmd_items"](make_msg(42))
    await handlers["cmd_last"](make_msg(42), SimpleNamespace(args="bad"))
    await handlers["cmd_unsubscribe"](make_msg(42))
    await handlers["cmd_subscribe"](make_msg(42), SimpleNamespace(args="sec"))
    for _ in range(6):
        await handlers["cmd_subscribe"](make_msg(999), SimpleNamespace(args="wrong"))
    assert any("недоступна" in r for r in replies)
    assert any("Слишком много" in r for r in replies)


async def test_telegram_bot_start_stop_and_render_lines() -> None:
    s = _s = Settings(
        _env_file=None, database_url="sqlite+aiosqlite:///:memory:", telegram_bot_token=""
    )
    tb = TelegramBot(_s, SimpleNamespace(stop_event=asyncio.Event(), notifiers=[]))
    tb.start()
    await tb.run_forever()
    await tb.stop()

    tn = TelegramNotifier(s)
    from models.events import EventType, NotificationEvent

    ev = NotificationEvent(
        event_type=EventType.DUMP,
        item_id="y5vw",
        title="Dump",
        fields={"drop_pct": -15.5, "avg": 12000.0, "items": ["y5vw"]},
    )
    html = tn.render_event(ev)
    assert "-15.5%" in html and "12 000" in html


async def test_seasonal_meta_worker_and_dlq_dead_transition(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'wcov.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            repo = HistoryRepository(ses)
            now = datetime.now(UTC)
            for i in range(5):
                await repo.add_sale("rn1z", 4, 0, 200.0, created_at=now - timedelta(hours=30 + i))
            for i in range(5):
                await repo.add_sale("rn1z", 4, 0, 80.0, created_at=now - timedelta(hours=1 + i))

            dlq = DLQRepository(ses)
            r_max = await dlq.add("discord", {"msg": "dead1"})
            r_max.attempts = 10
            r_fail = await dlq.add("discord", {"msg": "dead2"})
            r_fail.attempts = 9

        (tmp_path / "arts.yaml").write_text(
            "artifacts:\n  - {item_id: 'rn1z', name: 'Опал', tier: 'S', min_quality: 4}\n",
            encoding="utf-8",
        )
        reg = ArtifactRegistry(tmp_path / "arts.yaml")
        s = Settings(
            _env_file=None,
            database_url=db.dsn,
            meta_monitor_enabled=True,
            season_notifications_enabled=True,
            meta_check_interval_sec=0.05,
        )
        seasons_reg = SeasonRegistry(Path("config/seasons.yaml"))
        seasons = SeasonEngine(seasons_reg)
        seasons.is_seasonal = lambda *_a, **_kw: True  # type: ignore[method-assign]
        seasons.seasons_for = lambda *_a, **_kw: seasons_reg.all()[:1]  # type: ignore[method-assign]

        fail_notifier = SimpleNamespace(
            channel="discord",
            queue_size=0,
            replay_dlq=AsyncMock(return_value=(0, 1)),
        )
        metrics = MetricsCollector(enabled=False)
        container = SimpleNamespace(
            db=db,
            settings=s,
            artifacts=reg,
            seasons=seasons,
            scanner=SimpleNamespace(market_lots={}),
            bus=NotificationBus(db),
            notifiers=[fail_notifier],
            metrics=metrics,
            item_names={"rn1z": "Опал"},
        )
        stop = asyncio.Event()
        t_meta = asyncio.create_task(meta_monitor_worker(container, stop))
        t_dlq = asyncio.create_task(dlq_replay_worker(container, stop))
        await asyncio.sleep(0.25)
        stop.set()
        await asyncio.gather(t_meta, t_dlq)
        assert metrics.get("dlq_dead_total") >= 2
    finally:
        await db.close()


async def test_scanner_render_chart_and_cheapest_filter_new(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'chart.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        base = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
        rows = [
            {
                "item_id": "y5vw",
                "quality": 4,
                "upgrade": 0,
                "price": float(1000 + i * 10),
                "created_at": base + timedelta(days=i),
            }
            for i in range(6)
        ]
        async with db.session(write=True) as ses:
            repo = HistoryRepository(ses, rows_per_item=3, cheapest_only=True)
            picked = await repo.filter_new(rows, retention_days=3650)
            assert [r["price"] for r in picked] == [1000.0, 1010.0, 1020.0]
            await repo.bulk_insert(picked)
            # Expensive row should be skipped when ring buffer is full in cheapest_only mode
            assert (
                await repo.filter_new(
                    [
                        {
                            "item_id": "y5vw",
                            "quality": 4,
                            "upgrade": 0,
                            "price": 9999.0,
                            "created_at": base,
                        }
                    ],
                    retention_days=3650,
                )
                == []
            )

        s = Settings(_env_file=None, database_url=db.dsn, chart_enabled=True)
        scanner = AuctionScanner(
            settings=s,
            db=db,
            client=SimpleNamespace(),  # type: ignore[arg-type]
            registry=ArtifactRegistry(Path("config/artifacts.yaml")),
            seasons=SeasonEngine(SeasonRegistry(Path("config/seasons.yaml"))),
            bus=NotificationBus(db),
            metrics=MetricsCollector(enabled=False),
        )
        png = await scanner._render_chart(
            Lot(item_id="y5vw", price=900.0, quality=4, upgrade=0), "Скорлупа"
        )
        assert png is None  # < 4 buckets in DB -> gracefully returns None
    finally:
        await db.close()
