"""Discord notifier: embed build, batch send, DLQ fallback."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

from config.settings import Settings
from models.events import EventType, NotificationEvent
from models.lot import Lot
from notify.discord import DiscordNotifier


def make_settings(**kw) -> Settings:
    # _env_file=None: keep tests hermetic (repo .env must not leak webhooks/tokens in)
    return Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:", **kw)


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status = status
        self._payload = payload or {}
        self.headers: dict[str, str] = headers or {}

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class TestEmbeds:
    def test_build_embed_fields(self):
        notifier = DiscordNotifier(make_settings(), session=SimpleNamespace())
        lot = Lot(item_id="y5vw", lot_id="1", price=700.0, quality=4, upgrade=0)
        embed = notifier.build_embed(
            lot,
            item_name="Скорлупа",
            avg_price=1000.0,
            next_price=900.0,
            market_min=700.0,
            icon_url="https://raw.githubusercontent.com/EXBO-Studio/stalcraft-database/main/ru/icons/amulet/y5vw.png",
            db_records_count=42,
            has_chart=True,
        )
        # reference layout: fixed title, rarity colour, no native timestamp
        assert embed["title"] == "Выгодный лот обнаружен"
        assert embed["color"] == 0xE74C3C  # Исключительный — красный
        assert embed["thumbnail"]["url"].endswith("amulet/y5vw.png")
        assert "timestamp" not in embed
        names = [f["name"] for f in embed["fields"]]
        assert names == [
            "Предмет",
            "Качество",
            "Цена выкупа",
            "Следующий лот",
            "Профит со следующего (-5%)",
            "Средняя цена (БД)",
            "Профит от средней (-5%)",
        ]
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        assert fields["Предмет"] == "`Скорлупа (+0)`"
        assert fields["Качество"] == "Исключительный"
        assert fields["Цена выкупа"] == "**700 руб.**"
        assert fields["Следующий лот"] == "900 руб."
        # next profit: 900*0.95 - 700 = 155 -> +155 руб. (+22.1%)
        assert fields["Профит со следующего (-5%)"] == "**+155 руб. (+22.1%)**"
        assert fields["Средняя цена (БД)"] == "1 000 руб."
        # avg profit: 1000*0.95 - 700 = 250 -> +250 руб. (35.7%)
        assert fields["Профит от средней (-5%)"] == "+250 руб. (35.7%)"
        footer = embed["footer"]["text"]
        assert footer.startswith("Мониторинг аукциона • База: 42 шт. • ")
        # chart renders *inside* the card via attachment://
        assert embed["image"]["url"] == "attachment://chart.png"

    def test_build_embed_rarity_colors(self):
        notifier = DiscordNotifier(make_settings(), session=SimpleNamespace())
        q2 = Lot(item_id="y5vw", price=100.0, quality=2, upgrade=0)
        q3 = Lot(item_id="y5vw", price=100.0, quality=3, upgrade=0)
        embed2 = notifier.build_embed(q2, "X", None, None)
        embed3 = notifier.build_embed(q3, "X", None, None)
        assert embed2["color"] == 0x3498DB  # Особый — синий
        assert embed3["color"] == 0xB538D6  # Редкий — фиолетово-розовый
        f2 = {f["name"]: f["value"] for f in embed2["fields"]}
        f3 = {f["name"]: f["value"] for f in embed3["fields"]}
        assert f2["Качество"] == "Особый"
        assert f3["Качество"] == "Редкий"
        # no chart attached -> no image block at all
        assert "image" not in embed2

    def test_build_embed_no_avg(self):
        notifier = DiscordNotifier(make_settings(), session=SimpleNamespace())
        lot = Lot(item_id="y5vw", price=100.0, quality=2, upgrade=15)
        embed = notifier.build_embed(lot, "X", None, None, None, db_records_count=7)
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        assert fields["Средняя цена (БД)"] == "Н/Д"
        # заточенный лот без своей статистики продаж — наценка к базе "+0"
        assert fields["Профит от средней (-5%)"] == "+0"
        assert fields["Следующий лот"] == "Нет конкурентов"
        assert fields["Профит со следующего (-5%)"] == "—"
        assert notifier.build_embed(lot, "X", None, None)["title"] == "Выгодный лот обнаружен"

    def test_event_embed(self):
        notifier = DiscordNotifier(make_settings(), session=SimpleNamespace())
        event = NotificationEvent(
            event_type=EventType.DUMP,
            item_id="y5vw",
            title="Дамп",
            fields={"drop_pct": 25.0},
            detected_at=datetime.now(UTC),
        )
        embed = notifier.build_event_embed(event)
        assert "Дамп" in embed["title"]
        assert embed["fields"][0]["name"] == "drop_pct"


class TestSending:
    async def test_no_webhook_ok(self):
        notifier = DiscordNotifier(make_settings(), session=SimpleNamespace())
        assert await notifier._send_one({"embed": {}}) is True

    async def test_send_success(self):
        session = SimpleNamespace(post=lambda *a, **kw: FakeResponse(200))
        notifier = DiscordNotifier(
            make_settings(discord_webhook_url="http://hook"), session=session
        )
        assert await notifier._send_one({"embed": {}}) is True
        assert notifier._sent == 1

    async def test_send_failure_to_dlq(self):
        session = SimpleNamespace(post=lambda *a, **kw: FakeResponse(500))
        dlq: list[dict] = []

        async def dlq_factory(payload):
            dlq.append(payload)

        notifier = DiscordNotifier(
            make_settings(discord_webhook_url="http://hook", notify_send_interval_sec=0),
            session=session,
            dlq_factory=dlq_factory,
        )
        await notifier._send_batch([{"embed": {}, "chart_png": None}])
        assert len(dlq) == 1
        assert notifier._failed == 1

    async def test_queue_full_drops(self):
        notifier = DiscordNotifier(make_settings(notify_queue_size=1), session=SimpleNamespace())
        notifier.queue = asyncio.Queue(maxsize=1)
        await notifier.enqueue("a", {}, datetime.now(UTC))
        await notifier.enqueue("b", {}, datetime.now(UTC))  # dropped, no raise
        assert notifier.queue.qsize() == 1

    async def test_run_sender_drains(self):
        session = SimpleNamespace(post=lambda *a, **kw: FakeResponse(200))
        notifier = DiscordNotifier(
            make_settings(discord_webhook_url="http://hook", notify_send_interval_sec=0),
            session=session,
        )
        stop = asyncio.Event()
        await notifier.enqueue("a", {"embeds": []}, datetime.now(UTC))
        stop.set()
        await notifier.run_sender(stop)
        assert notifier._sent == 1


class TestRateLimitRetry:
    async def test_429_waits_retry_after_and_resends(self, monkeypatch):
        sleeps: list[float] = []

        async def fake_sleep(sec):
            sleeps.append(sec)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        responses = [FakeResponse(429, {"retry_after": 0.5}), FakeResponse(200)]
        it = iter(responses)
        session = SimpleNamespace(post=lambda *a, **kw: next(it))
        notifier = DiscordNotifier(
            make_settings(discord_webhook_url="http://hook", notify_send_interval_sec=0),
            session=session,
        )
        assert await notifier._send_one({"embed": {}}) is True
        assert notifier._sent == 1
        assert 0.5 in sleeps

    async def test_429_exhausted_goes_to_dlq(self, monkeypatch):
        async def fake_sleep(sec):
            return None

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        session = SimpleNamespace(post=lambda *a, **kw: FakeResponse(429, {"retry_after": 1}))
        dlq: list[dict] = []

        async def dlq_factory(payload):
            dlq.append(payload)

        notifier = DiscordNotifier(
            make_settings(discord_webhook_url="http://hook", notify_send_interval_sec=0),
            session=session,
            dlq_factory=dlq_factory,
        )
        ok = await notifier._send_one({"embed": {}})
        assert ok is False
        # _send_batch owns the failure counter and DLQ push; _send_one only reports.
        await notifier._send_batch([{"embed": {}}])
        assert notifier._failed == 1
        assert len(dlq) == 1
        assert dlq[0]["channel"] == "discord"
