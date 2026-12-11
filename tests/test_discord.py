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
            icon_url="https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/main/global/icons/artefact/biochemical/y5vw.png",
            db_records_count=42,
            has_chart=True,
        )
        # reference layout: fixed title, rarity colour, no native timestamp
        assert embed["title"] == "Выгодный лот обнаружен"
        assert embed["color"] == 0xE74C3C  # Исключительный — красный
        assert embed["thumbnail"]["url"].endswith("artefact/biochemical/y5vw.png")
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
            "Рейтинг лота",
            "Возраст лота",
        ]
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        assert fields["Предмет"] == "`Скорлупа (+0)`"
        assert fields["Качество"] == "Исключительный"
        assert fields["Цена выкупа"] == "**700 руб.**"
        assert fields["Следующий лот"] == "900 руб."
        # next profit: 900*0.95 - 700 = 155 -> +155 руб. (+22.1%)
        assert fields["Профит со следующего (-5%)"] == "**+155 руб. (+22.1%)**"
        assert fields["Средняя цена (БД)"] == "1 000 руб."
        # avg profit: 1000*0.95 - 700 = 250 -> +250 руб. (+35.7%)
        # signed_pct never emits "+-" and always marks positive percents with "+"
        assert fields["Профит от средней (-5%)"] == "+250 руб. (+35.7%)"
        assert "+-" not in fields["Профит от средней (-5%)"]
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
        # заточка без своей статистики: вместо чужой цены стока +0 — явный
        # маркер. Ring buffer holds 7 of the required 10 sales, so the DB
        # average is NOT used yet and the card shows the progress marker.
        assert fields["Средняя цена (БД)"] == "Н/Д (база: 7/10)"
        assert fields["Профит от средней (-5%)"] == "Н/Д"
        assert fields["Следующий лот"] == "Нет конкурентов"
        assert fields["Профит со следующего (-5%)"] == "—"
        assert notifier.build_embed(lot, "X", None, None)["title"] == "Выгодный лот обнаружен"

    def test_upgraded_lot_inherited_stock_avg(self):
        """Заточка +1..+14 без своей истории: средняя стока (+0) НИКОГДА не
        подставляется в карточку как собственная — только «Н/Д (нет продаж)» и
        «Н/Д» (живой баг: misleading \"Н/Д (цена к стоку +0)\")."""
        notifier = DiscordNotifier(make_settings(), session=SimpleNamespace())
        lot = Lot(item_id="y5vw", price=950.0, quality=2, upgrade=5)
        embed = notifier.build_embed(lot, "X", avg_price=1000.0, next_price=None)
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        # унаследованная средняя стока не показывается как своя
        assert fields["Средняя цена (БД)"] == "Н/Д (нет продаж)"
        assert fields["Профит от средней (-5%)"] == "Н/Д"
        assert "+-" not in fields["Профит от средней (-5%)"]
        assert "стоку" not in fields["Профит от средней (-5%)"]
        # с известной базой +0 — всё равно Н/Д (чужая цена не своя статистика)
        embed2 = notifier.build_embed(
            lot, "X", avg_price=1000.0, next_price=None, base_avg_price=900.0
        )
        fields2 = {f["name"]: f["value"] for f in embed2["fields"]}
        assert fields2["Профит от средней (-5%)"] == "Н/Д"
        assert "Нет своей статистики" not in fields2["Профит от средней (-5%)"]

    def test_partial_sample_marker_base_11_of_50(self):
        """Регресс: частичная выборка < 50 (min_sample_size) — в карточке
        прогресс-маркер «Н/Д (база: 11/50)», средняя БД не используется."""
        from utils.notify_card import build_lot_card_fields

        fields = {
            f["name"]: f["value"]
            for f in build_lot_card_fields(
                item_name="X",
                upgrade=7,
                quality=2,
                price=500.0,
                next_price=None,
                avg_price=1000.0,
                fee_pct=5.0,
                db_records_count=11,
                min_sample_size=50,
            )
        }
        assert fields["Средняя цена (БД)"] == "Н/Д (база: 11/50)"
        assert fields["Профит от средней (-5%)"] == "Н/Д"
        # full ring buffer (>= 50 sales): the average becomes a real baseline
        ok = {
            f["name"]: f["value"]
            for f in build_lot_card_fields(
                item_name="X",
                upgrade=7,
                quality=2,
                price=500.0,
                next_price=None,
                avg_price=1000.0,
                fee_pct=5.0,
                db_records_count=50,
                has_own_avg=True,
                min_sample_size=50,
            )
        }
        assert ok["Средняя цена (БД)"].startswith("1 000")
        assert ok["Профит от средней (-5%)"] != "Н/Д"

    def test_signed_helpers_no_plus_minus(self):
        from utils.notify_card import signed_money, signed_pct

        assert signed_money(-5750) == "-5 750 руб."
        assert signed_money(155) == "+155 руб."
        assert signed_money(0) == "+0"
        assert "+-" not in signed_money(-5750)
        assert signed_pct(-2.7) == "-2.7%"
        assert signed_pct(22.14) == "+22.1%"
        assert signed_pct(0) == "0.0%"
        assert "+-" not in signed_pct(-2.7)

    def test_footer_text_moscow_time(self):
        from datetime import datetime as dt

        from utils.notify_card import footer_text

        when = dt(2026, 12, 2, 13, 6, tzinfo=__import__("datetime").UTC)
        text = footer_text(10, when)
        assert "16:06" in text  # UTC 13:06 -> MSK 16:06
        assert "13:06" not in text

    def test_event_embed(self):
        notifier = DiscordNotifier(make_settings(), session=SimpleNamespace())
        event = NotificationEvent(
            event_type=EventType.DUMP,
            item_id="y5vw",
            title="Дамп",
            fields={"drop_pct": 25.0, "card": {"x": 1}, "icon_url": "http://i"},
            detected_at=datetime.now(UTC),
        )
        embed = notifier.build_event_embed(event)
        assert "Дамп" in embed["title"]
        names = [f["name"] for f in embed["fields"]]
        # technical keys are translated to human RU labels and hidden fields removed
        assert names == ["Падение"]
        assert embed["fields"][0]["value"] == "+25.0%"

    def test_season_start_embed_clean_ru(self):
        """SEASON_START card: title, 3 RU fields, resolved item names, no internals."""
        notifier = DiscordNotifier(make_settings(), session=SimpleNamespace())
        notifier.item_names = {"rn1z": "Опал", "wgwz": "Вольфрам"}
        event = NotificationEvent(
            event_type=EventType.SEASON_START,
            item_id="",
            title="Сезонный сдвиг рынка: Зима",
            fields={
                "season": "Зима",
                "period_days": "14 дн.",
                "items": ["rn1z", "wgwz"],
                "fast_adapt_weight": 3.0,
                "window_days": 14,
            },
            detected_at=datetime.now(UTC),
        )
        embed = notifier.build_event_embed(event, item_names=notifier.item_names)
        assert "Сезонный сдвиг рынка: Зима" in embed["title"]
        names = [f["name"] for f in embed["fields"]]
        assert names == ["Сезон", "Период анализа", "Актуальные артефакты"]
        values = {f["name"]: f["value"] for f in embed["fields"]}
        assert values["Сезон"] == "Зима"
        assert values["Период анализа"] == "14 дн."
        # raw ids must be resolved to Russian names
        assert values["Актуальные артефакты"] == "Опал, Вольфрам"
        assert "rn1z" not in values["Актуальные артефакты"]
        text = str(embed)
        assert "Быстрая адаптация" not in text and "fast_adapt_weight" not in text

    def test_season_start_resolves_ids_without_item_names(self):
        """Live bug: SEASON_START fired before the items DB hydrated, so the
        card leaked raw ids (rn1z, wgwz, ...). Even with item_names={} every
        tracked artifact must resolve to its Russian name via the offline
        config/artifacts.yaml fallback from the very first millisecond."""
        notifier = DiscordNotifier(make_settings(), session=SimpleNamespace())
        notifier.item_names = {}
        event = NotificationEvent(
            event_type=EventType.SEASON_START,
            item_id="",
            title="Сезонный сдвиг рынка: Зима",
            fields={
                "season": "Зима",
                "period_days": "14 дн.",
                "items": ["rn1z", "wgwz", "y5k0", "5rzo", "qo94"],
            },
            detected_at=datetime.now(UTC),
        )
        embed = notifier.build_event_embed(event, item_names=None)
        values = {f["name"]: f["value"] for f in embed["fields"]}
        resolved = values["Актуальные артефакты"]
        assert resolved == "Опал, Фаренгейт, Вихрь, Корка, Куриный бог"
        for raw in ("rn1z", "wgwz", "y5k0", "5rzo", "qo94"):
            assert raw not in resolved

    def test_fallback_artifact_names_cover_all_75(self):
        from notify.discord import _fallback_artifact_names

        names = _fallback_artifact_names()
        assert len(names) == 75
        assert names["rn1z"] == "Опал"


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


async def test_partial_webhook_failure_stores_hashes_and_replays_only_failed() -> None:
    import json

    hook_ok = "https://discord.com"
    hook_fail = "https://discord.com"
    sent_urls: list[str] = []
    fail_second = True

    def post(url, *a, **kw):
        sent_urls.append(url)
        if url == hook_fail and fail_second:
            return FakeResponse(500)
        return FakeResponse(200)

    notifier = DiscordNotifier(
        make_settings(
            discord_webhook_url=hook_ok,
            discord_extra_webhooks=[hook_fail],
            notify_send_interval_sec=0,
        ),
        session=SimpleNamespace(post=post),
    )
    payload: dict = {"embed": {"title": "Test"}}
    ok = await notifier._send_one(payload)
    assert ok is False
    assert sent_urls == [hook_ok, hook_fail, hook_fail]
    assert "webhooks" not in payload
    assert len(payload["webhook_hashes"]) == 1
    assert hook_fail not in json.dumps(payload)
    assert hook_ok not in json.dumps(payload)

    # Replay from DLQ sends ONLY to hook_fail, never duplicating hook_ok
    sent_urls.clear()
    fail_second = False
    sent_cnt, failed_cnt = await notifier.replay_dlq([payload])
    assert (sent_cnt, failed_cnt) == (1, 0)
    assert sent_urls == [hook_fail]
    assert "webhook_hashes" not in payload


async def test_discord_enqueue_queue_full_routes_to_dlq() -> None:
    from datetime import UTC, datetime

    dlq_items: list[dict] = []

    async def fake_dlq(entry: dict) -> None:
        dlq_items.append(entry)

    notifier = DiscordNotifier(
        make_settings(),
        session=SimpleNamespace(),
        dlq_factory=fake_dlq,
    )
    notifier.queue = asyncio.Queue(maxsize=1)
    now = datetime.now(UTC)
    await notifier.enqueue("sig-1", {"title": "First"}, now)
    await notifier.enqueue("sig-2", {"title": "Second"}, now)
    assert len(dlq_items) == 1
    assert dlq_items[0]["lot_sig"] == "sig-2"
