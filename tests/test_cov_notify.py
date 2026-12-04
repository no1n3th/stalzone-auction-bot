"""High-coverage tests for DiscordNotifier and TelegramBot/TelegramNotifier."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import SendMessage

from config.settings import Settings
from models.events import EventType, NotificationEvent
from notify.discord import DiscordNotifier, _discord_field
from notify.telegram_bot import (
    TelegramBot,
    TelegramNotifier,
    render_event_html,
)


def _settings(**kw) -> Settings:
    return Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        client_id="cid",
        client_secret="csec",
        **kw,
    )


async def test_discord_proxy_session_and_rotation() -> None:
    s = _settings(
        discord_webhook_url="https://discord.com",
        discord_proxy_urls="socks5://u:pass1@127.0.0.1:1081,socks5://u:pass2@127.0.0.1:1082",
        notify_send_interval_sec=0,
    )
    fake_sess = SimpleNamespace(
        closed=False,
        close=AsyncMock(),
        post=MagicMock(side_effect=OSError("proxy drop")),
    )
    with patch("aiohttp.ClientSession", return_value=fake_sess):
        n = DiscordNotifier(s, session=SimpleNamespace())
        assert n.rotator.enabled is True
        assert "pass1" not in n._masked_current()
        ok = await n._send_one({"embed": {"title": "T"}, "chart_png": b"PNG"})
        assert ok is False
        assert fake_sess.close.await_count >= 1
        await n.aclose()


def test_discord_field_formatting_and_card_colors() -> None:
    assert _discord_field("drop_pct", "not-a-num")["value"] == "not-a-num"
    assert _discord_field("price", 12345)["value"] == "12 345 ₽"

    n = DiscordNotifier(_settings(), session=SimpleNamespace())
    ev = NotificationEvent(
        event_type=EventType.LOT,
        item_id="y5vw",
        title="Fallback Title",
        fields={"card": {"card": True, "color": "invalid_hex", "fields": []}},
    )
    emb = n.build_event_embed(ev)
    assert emb["color"] == 0x2ECC71


def test_render_event_html_branches() -> None:
    assert render_event_html('{"card": broken') == '{"card": broken'
    assert render_event_html(12345) == "12345"
    long_card = {
        "card": True,
        "title": "T",
        "fields": [{"name": f"F{i}", "value": "x" * 250} for i in range(30)],
        "footer": {"text": "foot"},
    }
    out = render_event_html(long_card, limit=500)
    assert len(out) <= 500


async def test_telegram_notifier_errors_and_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(
        telegram_bot_token="123:tok", telegram_chat_ids="10,20", telegram_rate_per_sec=1000
    )

    class ErrBot:
        def __init__(self) -> None:
            self.calls = 0

        async def send_message(self, chat_id: int, text: str, **_kw):
            self.calls += 1
            if chat_id == 10:
                raise TelegramForbiddenError(
                    method=SendMessage(chat_id=10, text="x"), message="blocked"
                )
            raise RuntimeError("flood retry after 1")

        async def send_photo(self, chat_id: int, **_kw):
            raise TelegramNetworkError(method=SendMessage(chat_id=chat_id, text="x"), message="net")

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    n = TelegramNotifier(s, bot=ErrBot())
    ok = await n._send_one({"renderable": "hello", "chart_png": None})
    assert ok is False
    assert n._failed == 0


async def test_telegram_bot_lifecycle_and_polling_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(
        telegram_bot_token="123:tok",
        telegram_proxy_urls="socks5://u:sec@127.0.0.1:1081",
        telegram_api_base_url="http://localhost:8081",
    )
    stop = asyncio.Event()
    notifier = TelegramNotifier(s)
    container = SimpleNamespace(stop_event=stop, notifiers=[notifier], metrics=None)
    bot_wrapper = TelegramBot(s, container)

    fake_aiogram_bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(bot_wrapper, "_make_bot", lambda: fake_aiogram_bot)

    calls = 0

    async def fake_start_polling(_bot, **_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TelegramNetworkError(method=SendMessage(chat_id=1, text="x"), message="drop")
        stop.set()

    fake_dp = SimpleNamespace(start_polling=fake_start_polling)
    monkeypatch.setattr("notify.telegram_bot.build_dispatcher", lambda *_a: fake_dp)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    await bot_wrapper.run_forever()
    assert calls == 2
    assert fake_aiogram_bot.session.close.await_count >= 1


async def test_f39_proxy_rotation_metric() -> None:
    from metrics.metrics import MetricsCollector
    from notify.proxy_pool import ProxyRotator

    m = MetricsCollector(enabled=True)
    rot = ProxyRotator(
        "socks5://127.0.0.1:1081,socks5://127.0.0.1:1082", channel="discord", metrics=m
    )
    await rot.rotate("timeout")
    assert m.get("dpi_bypass_switches") == 1.0
    assert b"stalzone_dpi_bypass_switches" in m.render()


async def test_f46_telegram_polling_backoff_on_network_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _settings(telegram_bot_token="tok")
    stop = asyncio.Event()
    bot_wrapper = TelegramBot(s, SimpleNamespace(stop_event=stop, notifiers=[], metrics=None))
    monkeypatch.setattr(
        bot_wrapper,
        "_make_bot",
        lambda: SimpleNamespace(session=SimpleNamespace(close=AsyncMock())),
    )
    calls = 0

    async def fake_poll(_bot, **_kw):
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise TelegramNetworkError(method=SendMessage(chat_id=1, text="x"), message="drop")
        stop.set()

    sleeps: list[float] = []
    monkeypatch.setattr(
        "notify.telegram_bot.build_dispatcher", lambda *_a: SimpleNamespace(start_polling=fake_poll)
    )
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=sleeps.append))
    await bot_wrapper.run_forever()
    assert sleeps == [2.0, 4.0, 8.0]
