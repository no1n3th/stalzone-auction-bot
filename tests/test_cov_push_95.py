"""Push total test coverage above 95% across telegram_bot, workers, api/client, and engine."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from analytics.seasonality import SeasonEngine
from api.client import StalzoneClient, TokenInvalidError
from config.artifacts import ArtifactRegistry
from config.seasons import SeasonRegistry
from config.settings import Settings
from database.engine import Database
from database.repositories.history import HistoryRepository
from metrics.metrics import MetricsCollector
from models.events import EventType, NotificationEvent
from models.lot import Lot
from notify.feed import NotificationBus
from notify.telegram_bot import TelegramNotifier, build_dispatcher
from scanner.engine import AuctionScanner
from scanner.workers import history_sync_worker, season_monitor_worker


async def test_telegram_photo_fallbacks_and_member_db_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        telegram_bot_token="123456:ABCDEF",
        telegram_chat_ids="10",
        telegram_rate_per_sec=1000,
    )

    class PhotoFailBot:
        def __init__(self) -> None:
            self.msgs: list[tuple[int, str]] = []

        async def send_photo(self, chat_id: int, **_kw):
            raise RuntimeError("telegram photo error")

        async def send_message(self, chat_id: int, text: str, **_kw):
            self.msgs.append((chat_id, text))

    bot = PhotoFailBot()
    tn = TelegramNotifier(s, bot=bot)
    assert await tn._send_one({"renderable": {"title": "Chart"}, "chart_png": b"PNG"}) is True
    assert (
        await tn._send_one(
            {"renderable": {"card": True, "title": "Icon", "icon_url": "https://ex.com"}}
        )
        is True
    )
    assert len(bot.msgs) == 2

    # _is_member logs warning on DB error and denies non-static user
    from aiogram.types import Chat

    async def broken_subs():
        raise RuntimeError("db err")

    dp = build_dispatcher(s, SimpleNamespace(_telegram_subscribers=broken_subs))
    cmd_start = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "cmd_start")
    replies: list[str] = []
    msg = SimpleNamespace(
        chat=Chat(id=999, type="private"),
        answer=lambda txt, **_kw: replies.append(txt) or asyncio.sleep(0),
    )
    await cmd_start(msg)
    assert replies == []


async def test_workers_season_and_history_sync_stacked_and_headroom(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'w95.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        s = Settings(
            _env_file=None,
            database_url=db.dsn,
            season_notifications_enabled=True,
            season_check_interval_sec=0.05,
            history_sync_interval_sec=60.0,
            history_rows_per_item=50,
        )
        metrics = MetricsCollector(enabled=False)
        seasons = SeasonEngine(SeasonRegistry(Path("config/seasons.yaml")))
        seasons.check_transitions = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                NotificationEvent(event_type=EventType.SEASON_START, item_id="", title="S")
            ]
        )

        headroom_calls = 0

        def has_headroom(reserve: float = 20.0) -> bool:
            nonlocal headroom_calls
            headroom_calls += 1
            return headroom_calls > 1

        raw_hist = [
            {
                "price": 5000.0,
                "amount": 2,
                "time": "2026-12-01T12:00:00Z",
                "additional": {"qlt": 4, "ptn": 0},
            },
            {"price": -10.0, "amount": 1, "time": "2026-12-01T12:01:00Z", "additional": {}},
        ]
        container = SimpleNamespace(
            db=db,
            settings=s,
            seasons=seasons,
            bus=NotificationBus(db),
            notifiers=[],
            metrics=metrics,
            item_names={"y5vw": "Скорлупа"},
            artifacts=SimpleNamespace(ids=lambda: ["y5vw"]),
            rate_limiter=SimpleNamespace(has_headroom=has_headroom),
            client=SimpleNamespace(get_history=AsyncMock(return_value=raw_hist)),
        )
        stop = asyncio.Event()
        t_sea = asyncio.create_task(season_monitor_worker(container, stop))
        t_hist = asyncio.create_task(history_sync_worker(container, stop))
        await asyncio.sleep(2.3)
        stop.set()
        await asyncio.gather(t_sea, t_hist)
        assert metrics.get("seasonal_events") >= 1
        assert metrics.get("history_rows_stacked_seen") >= 1
    finally:
        await db.close()


async def test_api_client_oauth_401_and_scanner_chart_success(tmp_path: Path) -> None:
    s = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'ch_ok.db').as_posix()}",
        auth_method="token",
        client_id="cid",
        client_secret="csec",
        chart_enabled=True,
    )

    class Resp401:
        status = 401
        headers = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    c = StalzoneClient(s, SimpleNamespace(post=MagicMock(return_value=Resp401())), metrics=MetricsCollector(enabled=False))  # type: ignore[arg-type]
    with pytest.raises(TokenInvalidError):
        await c.token()

    db = Database(s.database_url, run_migrations=True)
    await db.connect()
    try:
        base = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
        async with db.session(write=True) as ses:
            repo = HistoryRepository(ses, rows_per_item=50)
            await repo.bulk_insert(
                [
                    {
                        "item_id": "y5vw",
                        "quality": 4,
                        "upgrade": 0,
                        "price": float(1000 + i * 50),
                        "created_at": base + timedelta(days=i),
                    }
                    for i in range(6)
                ]
            )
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
        assert png is not None and png[:4] == b"\x89PNG"
    finally:
        await db.close()
