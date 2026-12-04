"""TelegramNotifier: HTML rendering, send_message/send_photo, /subscribe."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from config.settings import Settings
from models.events import EventType, NotificationEvent
from notify.telegram_bot import (
    TelegramNotifier,
    build_dispatcher,
    render_event_html,
)


class RecordingBot:
    def __init__(self, fail_with: str | None = None) -> None:
        self.messages: list[tuple[int, str]] = []
        self.photos: list[tuple[int, Any, str]] = []
        self.fail_with = fail_with
        self._fail_once = True

    async def send_message(self, chat_id: int, text: str, **kw: Any) -> None:
        if self.fail_with and self._fail_once:
            self._fail_once = False
            raise RuntimeError(self.fail_with)
        self.messages.append((chat_id, text))

    async def send_photo(
        self, chat_id: int, photo: Any = None, caption: str = "", **kw: Any
    ) -> None:
        self.photos.append((chat_id, photo, caption))

    class _Session:
        async def close(self) -> None:
            pass

    session = _Session()


def make_settings(**kw: Any) -> Settings:
    base = {
        "_env_file": None,  # hermetic: repo .env must not leak into tests
        "client_id": "cid",
        "client_secret": "csecret",
        "telegram_bot_token": "ttoken",
        "telegram_chat_ids": "-1001234567890,42",
        "telegram_subscribe_secret": "s3cret",
    }
    base.update(kw)
    return Settings(**base)


class TestHtmlRendering:
    def test_render_event_escapes_html(self) -> None:
        s = make_settings()
        notifier = TelegramNotifier(s, bot=None)
        event = NotificationEvent(
            event_type=EventType.DUMP,
            item_id="KVUn",
            title="<b>Dump</b> & alert <script>x</script>",
            fields={"price": "100<b>"},
        )
        html = notifier.render_event(event, item_name="Amulet <Kun>")
        assert "<b>&lt;b&gt;Dump&lt;/b&gt;" in html  # own markup + escaped user text
        assert "&amp; alert" in html
        assert "&lt;script&gt;" in html and "<script>" not in html
        assert "Amulet &lt;Kun&gt;" in html
        # RU human label for the technical key + signed pct without "+-"
        assert "Цена выкупа: <code>100&lt;b&gt;</code>" in html

    def test_render_lot_card_compact(self) -> None:
        """Lot events carry the canonical card payload — rendered without emoji walls."""
        import json as _json

        s = make_settings()
        notifier = TelegramNotifier(s, bot=None)
        card = {
            "card": True,
            "title": "Выгодный лот обнаружен",
            "icon_url": "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/main/global/icons/artefact/biochemical/y5vw.png",
            "fields": [
                {"name": "Предмет", "value": "`Скорлупа (+0)`", "inline": False},
                {"name": "Цена выкупа", "value": "**700 руб.**", "inline": False},
            ],
            "footer": "Мониторинг аукциона • База: 42 шт. • 2.12.2026 15:30",
        }
        event = NotificationEvent(
            event_type=EventType.LOT,
            item_id="y5vw",
            title="Выгодный лот обнаружен",
            fields={"card": card},
        )
        renderable = notifier.render_event(event)
        payload = _json.loads(renderable)
        assert payload["card"] is True
        assert payload["icon_url"].endswith("artefact/biochemical/y5vw.png")
        html = render_event_html(renderable)
        assert html.startswith("<b>Выгодный лот обнаружен</b>")
        assert "Предмет: Скорлупа (+0)" in html  # markdown stripped, no emoji
        assert "Цена выкупа: 700 руб." in html
        assert "Мониторинг аукциона • База: 42 шт." in html
        assert "💰" not in html and "✨" not in html

    def test_render_payload_dict(self) -> None:
        payload = {"title": "T<i>", "description": "d & e", "fields": [{"name": "n", "value": "v"}]}
        html = render_event_html(payload)
        assert "T&lt;i&gt;" in html
        assert "d &amp; e" in html

    def test_render_truncates_long_text(self) -> None:
        html = render_event_html("x" * 9000)
        assert len(html) <= 4096

    def test_season_start_render_clean_ru(self) -> None:
        """SEASON_START telegram card: RU labels, resolved names, no internals."""
        s = make_settings()
        notifier = TelegramNotifier(s, bot=None)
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
        )
        html = notifier.render_event(event)
        assert "<b>Сезонный сдвиг рынка: Зима</b>" in html
        assert "Сезон: <code>Зима</code>" in html
        assert "Период анализа: <code>14 дн.</code>" in html
        assert "Актуальные артефакты: <code>Опал, Вольфрам</code>" in html
        # raw ids and internal coefficients never leak into the card
        assert "rn1z" not in html and "wgwz" not in html
        assert "Быстрая адаптация" not in html and "fast_adapt_weight" not in html


class TestSending:
    async def test_send_message_to_all_negative_and_positive_chats(self) -> None:
        s = make_settings()

        class TextOnlyBot(RecordingBot):
            async def send_photo(
                self, chat_id: int, photo: Any = None, caption: str = "", **kw: Any
            ) -> None:
                raise RuntimeError("photo upload failed")

        bot = TextOnlyBot()
        notifier = TelegramNotifier(s, bot=bot)
        await notifier.enqueue("k1", {"title": "Hello"}, datetime.now(UTC))
        stop = asyncio.Event()
        task = asyncio.create_task(notifier.run_sender(stop))
        for _ in range(50):
            if bot.messages:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=5)
        chats = {chat for chat, _ in bot.messages}
        assert chats == {-1001234567890, 42}  # negative group ids supported

    async def test_icon_url_sends_photo_when_no_chart(self) -> None:
        """Without a chart the item icon (EXBO URL) goes as the photo."""
        s = make_settings()
        bot = RecordingBot()
        notifier = TelegramNotifier(s, bot=bot)
        card = {
            "card": True,
            "title": "Выгодный лот обнаружен",
            "icon_url": "https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/main/global/icons/artefact/biochemical/y5vw.png",
            "fields": [{"name": "Предмет", "value": "`Скорлупа (+0)`"}],
            "footer": "Мониторинг аукциона • База: 5 шт. • 2.12.2026 15:30",
        }
        await notifier.enqueue("ki", card, datetime.now(UTC), chart_png=None)
        stop = asyncio.Event()
        task = asyncio.create_task(notifier.run_sender(stop))
        for _ in range(50):
            if bot.photos:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=5)
        assert bot.photos
        chats = {chat for chat, _, _ in bot.photos}
        assert chats == {-1001234567890, 42}
        _, photo, caption = bot.photos[0]
        assert photo == card["icon_url"]  # remote URL passed straight to TG
        assert caption.startswith("<b>Выгодный лот обнаружен</b>")

    async def test_icon_photo_failure_falls_back_to_message(self) -> None:
        s = make_settings()

        class BrokenPhotoBot(RecordingBot):
            async def send_photo(
                self, chat_id: int, photo: Any = None, caption: str = "", **kw: Any
            ) -> None:
                raise RuntimeError("telegram cannot fetch url")

        bot = BrokenPhotoBot()
        notifier = TelegramNotifier(s, bot=bot)
        card = {
            "card": True,
            "title": "Выгодный лот обнаружен",
            "icon_url": "https://example.invalid/icon.png",
            "fields": [],
            "footer": "f",
        }
        await notifier.enqueue("kf", card, datetime.now(UTC), chart_png=None)
        ok = await notifier._send_one(
            {"key": "kf", "renderable": card, "detected_at": None, "chart_png": None}
        )
        assert ok is True  # graceful degradation, not a failure
        assert len(bot.messages) == 2  # both chats got plain text instead
        assert not bot.photos

    async def test_chart_png_uses_send_photo_with_caption(self) -> None:
        s = make_settings()
        bot = RecordingBot()
        notifier = TelegramNotifier(s, bot=bot)
        await notifier.enqueue("k2", {"title": "Chart"}, datetime.now(UTC), chart_png=b"PNGDATA")
        stop = asyncio.Event()
        task = asyncio.create_task(notifier.run_sender(stop))
        for _ in range(50):
            if bot.photos:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=5)
        assert bot.photos
        _, photo, caption = bot.photos[0]
        assert caption.startswith("<b>Chart</b>")
        assert len(caption) <= 1024
        assert type(photo).__name__ == "BufferedInputFile"

    async def test_failure_goes_to_dlq_with_channel(self) -> None:
        s = make_settings()

        class BrokenBot(RecordingBot):
            async def send_message(self, chat_id: int, text: str, **kw: Any) -> None:
                raise RuntimeError("boom")

        dlq: list[dict[str, Any]] = []

        async def dlq_factory(entry: dict[str, Any]) -> None:
            dlq.append(entry)

        notifier = TelegramNotifier(s, bot=BrokenBot(), dlq_factory=dlq_factory)
        payload = {
            "key": "k3",
            "renderable": {"title": "X"},
            "detected_at": None,
            "chart_png": None,
        }
        ok = await notifier._send_one(payload)
        assert not ok
        sent, failed = await notifier.replay_dlq([payload])
        assert (sent, failed) == (0, 1)
        # run_sender drains queue and pushes failures to DLQ with channel tag
        await notifier.enqueue("k3", {"title": "X"}, datetime.now(UTC))
        stop = asyncio.Event()
        stop.set()
        await asyncio.wait_for(notifier.run_sender(stop), timeout=10)
        assert any(e.get("channel") == "telegram" for e in dlq)

    async def test_subscribers_provider_merged(self) -> None:
        s = make_settings(telegram_chat_ids="42")

        async def providers() -> list[int]:
            return [-555, 42]

        notifier = TelegramNotifier(s, bot=None, subscribers_provider=providers)
        assert await notifier.targets() == [-555, 42]


class TestSubscribeCommand:
    async def _run_handler(
        self, args: str | None, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[str, Any]:
        from aiogram.types import Chat

        s = make_settings()
        answered: list[str] = []

        class FakeMsg:
            chat = Chat(id=1, type="private")

            async def answer(self, text: str, **kw: Any) -> None:
                answered.append(text)

        class FakeCmd:
            def __init__(self, a: str | None) -> None:
                self.args = a

        db_calls: list[int] = []

        class FakeRepo:
            def __init__(self, session: Any) -> None:
                pass

            async def add(self, chat_id: int, username: str = "") -> None:
                db_calls.append(chat_id)

        class FakeSessionCM:
            async def __aenter__(self) -> Any:
                return object()

            async def __aexit__(self, *exc: Any) -> bool:
                return False

        class FakeDB:
            def session(self) -> FakeSessionCM:
                return FakeSessionCM()

        import database.repositories.telegram as tg_repo_mod

        monkeypatch.setattr(tg_repo_mod, "TelegramSubscriberRepository", FakeRepo)
        container = type("C", (), {"db": FakeDB()})()
        dp = build_dispatcher(s, container)
        handler = None
        # locate the subscribe handler among registered message handlers
        from aiogram.filters import Command

        for h in dp.message.handlers:
            callback = h.callback
            if getattr(callback, "__name__", "") == "cmd_subscribe":
                handler = callback
                flt = h.filters[0]
                inner = getattr(flt, "callback", flt)
                assert isinstance(inner, Command)
                break
        assert handler is not None
        await handler(message=FakeMsg(), command=FakeCmd(args))
        return (answered[0] if answered else ""), db_calls

    async def test_wrong_secret_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        answer, calls = await self._run_handler("wrong", monkeypatch)
        assert "Неверная" in answer
        assert calls == []

    async def test_empty_secret_configured_rejects_everything(self) -> None:
        from aiogram.types import Chat

        s = make_settings(telegram_subscribe_secret="")
        answered: list[str] = []

        class FakeMsg:
            chat = Chat(id=1, type="private")

            async def answer(self, text: str, **kw: Any) -> None:
                answered.append(text)

        class FakeCmd:
            args = "anything"

        container = type("C", (), {"db": None})()
        dp = build_dispatcher(s, container)
        for h in dp.message.handlers:
            if getattr(h.callback, "__name__", "") == "cmd_subscribe":
                await h.callback(message=FakeMsg(), command=FakeCmd())
                break
        assert "Неверная" in answered[0]

    async def test_correct_secret_subscribs_chat(self, monkeypatch: pytest.MonkeyPatch) -> None:
        answer, calls = await self._run_handler("s3cret", monkeypatch)
        assert "✅" in answer
        assert calls == [1]


class TestSubscribePrivateAndExceptionsT14:
    async def test_subscribe_rejected_in_group_chat(self) -> None:
        from types import SimpleNamespace

        from aiogram.filters import CommandObject
        from aiogram.types import Chat, User

        from config.settings import Settings
        from notify.telegram_bot import build_dispatcher

        s = Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            telegram_subscribe_secret="secret123",
        )
        dp = build_dispatcher(s, SimpleNamespace(db=None, notifiers=[]))
        answers: list[str] = []
        msg = SimpleNamespace(
            chat=Chat(id=-100500, type="group"),
            from_user=User(id=42, is_bot=False, first_name="U"),
            answer=lambda text, **_kw: answers.append(text) or asyncio.sleep(0),
            delete=lambda: asyncio.sleep(0),
        )
        handler = next(
            h.callback for h in dp.message.handlers if h.callback.__name__ == "cmd_subscribe"
        )
        await handler(msg, CommandObject(command="subscribe", args="secret123"))
        assert (
            answers
            and "\u043b\u0438\u0447\u043d\u043e\u043c \u0447\u0430\u0442\u0435" in answers[0]
        )

    async def test_telegram_retry_after_sleeps_and_retries(self) -> None:
        from aiogram.exceptions import TelegramRetryAfter
        from aiogram.methods import SendMessage

        from config.settings import Settings
        from notify.telegram_bot import TelegramNotifier

        calls = 0

        class FakeBot:
            async def send_message(self, chat_id: int, text: str, **_kw):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise TelegramRetryAfter(
                        method=SendMessage(chat_id=chat_id, text=text),
                        message="Flood",
                        retry_after=0.1,
                    )
                return True

        s = Settings(
            _env_file=None, database_url="sqlite+aiosqlite:///:memory:", telegram_chat_ids="12345"
        )
        notifier = TelegramNotifier(s, bot=FakeBot())
        ok = await notifier._send_one({"renderable": "hello", "chart_png": None})
        assert ok is True
        assert calls == 2


async def test_telegram_notifier_returns_false_until_bot_ready() -> None:
    from config.settings import Settings
    from notify.telegram_bot import TelegramNotifier

    bot_box: list = [None]
    sent: list[str] = []

    class FakeBot:
        async def send_message(self, chat_id: int, text: str, **_kw):
            sent.append(text)
            return True

    s = Settings(
        _env_file=None, database_url="sqlite+aiosqlite:///:memory:", telegram_chat_ids="12345"
    )
    notifier = TelegramNotifier(s, bot=None, bot_provider=lambda: bot_box[0])
    assert await notifier._send_one({"renderable": "early", "chart_png": None}) is False
    bot_box[0] = FakeBot()
    assert await notifier._send_one({"renderable": "early", "chart_png": None}) is True
    assert sent == ["early"]


async def test_f30_subscribe_rate_limit_persists_across_restart(tmp_path) -> None:
    from aiogram.filters import CommandObject
    from aiogram.types import Chat, User

    from database.engine import Database

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'f30.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        s = make_settings()
        answers: list[str] = []

        def _make_msg(uid: int):
            return type(
                "M",
                (),
                {
                    "chat": Chat(id=uid, type="private"),
                    "from_user": User(id=uid, is_bot=False, first_name="U"),
                    "answer": staticmethod(
                        lambda text, **_kw: answers.append(text) or asyncio.sleep(0)
                    ),
                    "delete": staticmethod(lambda: asyncio.sleep(0)),
                },
            )()

        dp1 = build_dispatcher(s, type("C", (), {"db": db, "notifiers": []})())
        h1 = next(
            h.callback for h in dp1.message.handlers if h.callback.__name__ == "cmd_subscribe"
        )
        for _ in range(5):
            await h1(
                message=_make_msg(777001), command=CommandObject(command="subscribe", args="bad")
            )

        dp2 = build_dispatcher(s, type("C", (), {"db": db, "notifiers": []})())
        h2 = next(
            h.callback for h in dp2.message.handlers if h.callback.__name__ == "cmd_subscribe"
        )
        answers.clear()
        await h2(
            message=_make_msg(777001), command=CommandObject(command="subscribe", args="s3cret")
        )
        assert (
            answers
            and "\u0421\u043b\u0438\u0448\u043a\u043e\u043c \u043c\u043d\u043e\u0433\u043e"
            in answers[0]
        )
    finally:
        await db.close()
