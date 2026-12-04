"""Targeted tests for new CLI, DLQ poison handling, filter_new, session_ro, and /status."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.types import Chat

from config.settings import Settings
from database.engine import Database
from database.migrate import main as migrate_main
from database.repositories.history import HistoryRepository
from database.repositories.misc import DLQRepository
from metrics.metrics import MetricsCollector
from notify.telegram_bot import build_dispatcher
from scanner import scheduler as sched_mod
from scanner.workers import dlq_replay_worker


def test_database_migrate_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "cli_mig.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file.as_posix()}")
    from config.settings import get_settings

    get_settings.cache_clear()
    try:
        assert migrate_main(["upgrade"]) == 0
        assert migrate_main(["preflight"]) == 0
        assert migrate_main(["check"]) == 0
    finally:
        get_settings.cache_clear()


async def test_session_ro_and_filter_new_and_prune(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'ro.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        base = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
        rows = [
            {
                "item_id": "y5vw",
                "quality": 4,
                "upgrade": 0,
                "price": float(1000 + i),
                "created_at": base + timedelta(seconds=i),
            }
            for i in range(5)
        ]
        async with db.session(write=True) as ses:
            repo = HistoryRepository(ses, rows_per_item=3)
            fresh = await repo.filter_new(rows, retention_days=3650)
            assert len(fresh) == 3
            assert await repo.bulk_insert(fresh) == 3

        async with db.session_ro() as ro_ses:
            ro_repo = HistoryRepository(ro_ses, rows_per_item=3)
            assert await ro_repo.sample_size("y5vw", 4, 0) == 3
            assert await ro_repo.filter_new(rows, retention_days=3650) == []

        async with db.session(write=True) as ses:
            repo = HistoryRepository(ses, rows_per_item=3)
            pruned = await repo.prune_older_than(0, batch_size=2)
            assert pruned == 3
    finally:
        await db.close()


async def test_dlq_replay_worker_handles_poison_json_and_retry(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'dlq.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            repo = DLQRepository(ses)
            bad_row = await repo.add("discord", {"ok": 1})
            bad_row.payload = "{broken-json"
            await repo.add("discord", {"msg": "hello"})

        replayed: list[dict] = []

        class FakeDiscord:
            channel = "discord"
            queue_size = 0

            async def replay_dlq(self, payloads: list[dict]) -> tuple[int, int]:
                replayed.extend(payloads)
                return 1, 0

        metrics = MetricsCollector(enabled=False)
        stop = asyncio.Event()
        container = SimpleNamespace(
            db=db,
            settings=Settings(_env_file=None, database_url=db.dsn),
            notifiers=[FakeDiscord()],
            metrics=metrics,
        )
        task = asyncio.create_task(dlq_replay_worker(container, stop))
        await asyncio.sleep(0.25)
        stop.set()
        await task

        assert len(replayed) == 1
        assert replayed[0]["msg"] == "hello"
        async with db.session_ro() as ses:
            repo = DLQRepository(ses)
            assert await repo.count_pending() == 1  # broken json rescheduled, not stuck
    finally:
        await db.close()


async def test_telegram_status_shows_last_scan_and_dlq(monkeypatch: pytest.MonkeyPatch) -> None:
    s = Settings(
        _env_file=None, database_url="sqlite+aiosqlite:///:memory:", telegram_chat_ids="42"
    )
    monkeypatch.setattr(sched_mod, "LAST_SUCCESSFUL_SCAN_TS", 1_700_000_000.0)
    metrics = MetricsCollector(enabled=False)
    metrics.set_gauge("dlq_pending", 2.0)
    metrics.set_gauge("dlq_dead", 1.0)
    dp = build_dispatcher(s, SimpleNamespace(metrics=metrics, notifiers=[]))
    cmd_status = next(
        h.callback for h in dp.message.handlers if h.callback.__name__ == "cmd_status"
    )
    replies: list[str] = []
    msg = SimpleNamespace(
        chat=Chat(id=42, type="private"),
        answer=lambda txt, **_kw: replies.append(txt) or asyncio.sleep(0),
    )
    await cmd_status(msg)
    assert replies
    assert "DLQ (pending/dead): 2/1" in replies[0]
    assert "ещё не было" not in replies[0]


async def test_proxy_rotator_and_shutdown_info(tmp_path: Path) -> None:
    from notify.proxy_pool import ProxyRotator
    from utils.logging_config import read_last_shutdown_info

    rot = ProxyRotator(
        "socks5://u:p1@127.0.0.1:1081,socks5://u:p2@127.0.0.1:1082", channel="discord"
    )
    assert rot.enabled is True
    assert rot.current_proxy and "1081" in rot.current_proxy
    nxt = await rot.rotate("timeout")
    assert nxt and "1082" in nxt

    empty_rot = ProxyRotator("")
    assert empty_rot.enabled is False
    assert await empty_rot.rotate("noop") is None

    log_file = tmp_path / "bot.log"
    assert read_last_shutdown_info(log_file)["reason"] == "Чистый старт"
    log_file.write_text(
        '{"timestamp": "2026-12-01T10:00:00Z", "event": "bot_stopped"}\n', encoding="utf-8"
    )
    assert read_last_shutdown_info(log_file)["reason"] == "Плановая остановка"


async def test_telegram_commands_and_meta_worker(tmp_path: Path) -> None:
    from analytics.seasonality import SeasonEngine
    from config.artifacts import ArtifactRegistry
    from config.seasons import SeasonRegistry
    from database.repositories.misc import NotificationsRepository
    from scanner.workers import meta_monitor_worker

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'cmd.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            await NotificationsRepository(ses).add("dump", "y5vw", {"drop_pct": 25.0})
            repo = HistoryRepository(ses)
            now = datetime.now(UTC)
            for i in range(5):
                await repo.add_sale("y5vw", 4, 0, 100.0, created_at=now - timedelta(hours=30 + i))
            for i in range(5):
                await repo.add_sale("y5vw", 4, 0, 50.0, created_at=now - timedelta(hours=1 + i))

        (tmp_path / "arts.yaml").write_text(
            "artifacts:\n  - {item_id: 'y5vw', name: 'Скорлупа', tier: 'D', min_quality: 4}\n",
            encoding="utf-8",
        )
        reg = ArtifactRegistry(tmp_path / "arts.yaml")
        s = Settings(
            _env_file=None,
            database_url=db.dsn,
            telegram_chat_ids="42",
            meta_monitor_enabled=True,
            meta_check_interval_sec=0.05,
        )
        metrics = MetricsCollector(enabled=False)
        published: list = []

        class FakeBus:
            async def publish(self, ev):
                published.append(ev)

        container = SimpleNamespace(
            db=db,
            settings=s,
            artifacts=reg,
            seasons=SeasonEngine(SeasonRegistry(Path("config/seasons.yaml"))),
            scanner=SimpleNamespace(market_lots={}),
            bus=FakeBus(),
            notifiers=[],
            metrics=metrics,
            item_names={"y5vw": "Скорлупа"},
        )
        dp = build_dispatcher(s, container)
        handlers = {h.callback.__name__: h.callback for h in dp.message.handlers}
        replies: list[str] = []
        msg = SimpleNamespace(
            chat=Chat(id=42, type="private"),
            answer=lambda txt, **_kw: replies.append(txt) or asyncio.sleep(0),
        )
        await handlers["cmd_start"](msg)
        await handlers["cmd_items"](msg)
        await handlers["cmd_last"](msg, SimpleNamespace(args="5"))
        assert len(replies) == 3

        stop = asyncio.Event()
        task = asyncio.create_task(meta_monitor_worker(container, stop))
        await asyncio.sleep(0.2)
        stop.set()
        await task
        assert any(e.item_id == "y5vw" for e in published)
    finally:
        await db.close()


async def test_icon_hydration_and_discord_card_and_dip_buy(tmp_path: Path) -> None:
    from analytics.seasonality import SeasonEngine
    from config.artifacts import ArtifactRegistry
    from config.seasons import SeasonRegistry
    from models.events import EventType, NotificationEvent
    from models.lot import Lot
    from notify.discord import DiscordNotifier
    from notify.feed import NotificationBus
    from scanner.engine import AuctionScanner
    from scanner.workers import _hydrate_registry_icon_categories

    (tmp_path / "arts.yaml").write_text(
        "artifacts:\n  - {item_id: 'rn1z', name: 'Опал', tier: 'S'}\n",
        encoding="utf-8",
    )
    reg = ArtifactRegistry(tmp_path / "arts.yaml")
    c = SimpleNamespace(artifacts=reg)
    _hydrate_registry_icon_categories(
        c, {"rn1z": {"icon_path": "global/icons/artefact/thermal/rn1z.png"}}
    )
    assert reg.get("rn1z").icon_category == "thermal"  # type: ignore[union-attr]

    s = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'dip.db').as_posix()}",
        season_notifications_enabled=True,
        chart_enabled=False,
    )
    disc = DiscordNotifier(s, session=SimpleNamespace())
    card_ev = NotificationEvent(
        event_type=EventType.LOT,
        item_id="rn1z",
        title="Выгодный лот",
        fields={
            "card": {
                "card": True,
                "title": "Выгодный лот обнаружен",
                "color": "#2ECC71",
                "icon_url": "https://example.com",
                "footer": "footer",
                "fields": [{"name": "Предмет", "value": "Опал", "inline": False}],
            }
        },
    )
    emb = disc.render_event(card_ev)
    assert emb["title"] == "Выгодный лот обнаружен"

    db = Database(s.database_url, run_migrations=True)
    await db.connect()
    try:
        preseason = SimpleNamespace(avg_before=lambda *_a, **_kw: asyncio.sleep(0, result=1000.0))
        seasons_reg = SeasonRegistry(Path("config/seasons.yaml"))
        seasons = SeasonEngine(seasons_reg)
        seasons.is_seasonal = lambda *_a, **_kw: True  # type: ignore[method-assign]
        seasons.seasons_for = lambda *_a, **_kw: seasons_reg.all()[:1]  # type: ignore[method-assign]
        scanner = AuctionScanner(
            settings=s,
            db=db,
            client=SimpleNamespace(),  # type: ignore[arg-type]
            registry=reg,
            seasons=seasons,
            bus=NotificationBus(db),
            metrics=MetricsCollector(enabled=False),
            preseason_provider=preseason,
        )
        await scanner._check_dip_buy(
            "rn1z", [Lot(item_id="rn1z", price=500.0, quality=4, upgrade=0)]
        )
        await scanner._check_dip_buy(
            "rn1z", [Lot(item_id="rn1z", price=500.0, quality=4, upgrade=0)]
        )
    finally:
        await db.close()


async def test_items_db_worker_startup_and_sync(tmp_path: Path) -> None:
    from config.artifacts import ArtifactRegistry
    from scanner.workers import items_db_worker

    db_file = tmp_path / "items.db.json"
    db_file.write_text(
        '{"rn1z": {"name": "Опал", "category": "artefact/thermal", "icon_path": "global/icons/artefact/thermal/rn1z.png"}}',
        encoding="utf-8",
    )
    (tmp_path / "arts.yaml").write_text(
        "artifacts:\n  - {item_id: 'rn1z', name: 'Опал', tier: 'S'}\n",
        encoding="utf-8",
    )
    reg = ArtifactRegistry(tmp_path / "arts.yaml")
    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        items_db_path=str(db_file),
        items_sync_interval_sec=60,
    )
    client = SimpleNamespace(sync_items_db=lambda *_a, **_kw: asyncio.sleep(0, result=(1, [])))
    container = SimpleNamespace(
        settings=s,
        client=client,
        artifacts=reg,
        item_names={},
        item_icons={},
        scanner=SimpleNamespace(item_names={}, item_icons={}),
    )
    stop = asyncio.Event()
    task = asyncio.create_task(items_db_worker(container, stop))
    await asyncio.sleep(0.15)
    stop.set()
    await task
    assert container.item_names["rn1z"] == "Опал"


def test_format_and_notify_card_helpers() -> None:
    from utils.format import format_pct, format_price
    from utils.notify_card import (
        icon_path_for,
        normalize_icon_url,
        rarity_int,
        resolve_artifact_icon_path,
        signed_money,
        signed_pct,
    )

    assert format_price(None) == "Н/Д"
    assert format_price(float("nan")) == "Н/Д"
    assert format_price(-1500.0) == "-1 500 ₽"
    assert format_price(1500.0, currency="") == "1 500"
    assert format_pct(None) == "Н/Д"
    assert format_pct(float("inf")) == "Н/Д"
    assert format_pct(-5.2) == "-5.2%"

    assert rarity_int(4) == 0xE74C3C
    assert signed_money(None) == "Н/Д"
    assert signed_pct(None) == "0%"
    assert (
        icon_path_for("y5vw", "ru/icons/artefact/biochemical")
        == "global/icons/artefact/biochemical/y5vw.png"
    )
    assert normalize_icon_url(None) == ""
    assert normalize_icon_url("global/icons/artefact/thermal/rn1z.png").endswith("/rn1z.png")
    assert resolve_artifact_icon_path(
        "y5vw", ["global/icons/artefact/biochemical/y5vw.png"]
    ).endswith("y5vw.png")
    assert resolve_artifact_icon_path("unknown_art").endswith("unknown_art.png")
