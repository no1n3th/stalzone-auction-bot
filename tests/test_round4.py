"""Phase 0..5 regression tests for Round 4 (F-01..F-25)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


def test_f01_api_config_prod_default_and_explicit_demo_flag() -> None:
    from config.settings import (
        DEFAULT_BASE_API_URL,
        DEMO_BASE_API_URL,
        PROD_BASE_API_URL,
        ConfigurationError,
        Settings,
    )

    assert PROD_BASE_API_URL.endswith("eapi.stalcraft.net")
    assert DEFAULT_BASE_API_URL == PROD_BASE_API_URL
    assert DEMO_BASE_API_URL.endswith("dapi.stalcraft.net")

    # Without explicit API_DEMO_MODE=true, missing credentials MUST fail fast even on eapi host
    s_prod = Settings(_env_file=None, client_id="", client_secret="")
    assert s_prod.api_demo_mode is False
    assert s_prod.is_demo_mode is False
    with pytest.raises(ConfigurationError):
        s_prod.validate_api_credentials()

    # Explicit API_DEMO_MODE=true allows smoke run without credentials
    s_demo = Settings(_env_file=None, api_demo_mode=True, client_id="", client_secret="")
    assert s_demo.is_demo_mode is True
    s_demo.validate_api_credentials()
    assert Path("scripts/smoke_api.py").is_file()


def test_f03_compose_stop_grace_period_and_settings() -> None:
    import yaml

    from config.settings import Settings

    s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:")
    assert s.shutdown_grace_sec >= 45.0

    c1 = yaml.safe_load(Path("docker-compose.yml").read_text(encoding="utf-8"))
    c2 = yaml.safe_load(Path("docker-compose.prod.yml").read_text(encoding="utf-8"))
    assert c1["services"]["stalzone"]["stop_grace_period"] == "60s"
    assert c2["services"]["stalzone"]["stop_grace_period"] == "60s"


async def test_f06_telegram_icon_photo_retry_after_propagates_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage, SendPhoto

    from config.settings import Settings
    from notify.telegram_bot import TelegramNotifier

    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        telegram_bot_token="tok",
        telegram_chat_ids="42",
        telegram_rate_per_sec=1000,
    )
    calls = 0

    class FloodPhotoBot:
        async def send_photo(self, chat_id: int, **_kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TelegramRetryAfter(
                    method=SendPhoto(chat_id=chat_id, photo="x"), message="flood", retry_after=0.05
                )
            raise RuntimeError("tg cannot fetch url")

        async def send_message(self, chat_id: int, text: str, **_kw):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise TelegramRetryAfter(
                    method=SendMessage(chat_id=chat_id, text=text),
                    message="flood",
                    retry_after=0.05,
                )
            return True

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    tn = TelegramNotifier(s, bot=FloodPhotoBot())
    card = {
        "card": True,
        "title": "T",
        "icon_url": "https://example.com",
        "fields": [],
        "footer": "f",
    }
    ok = await tn._send_one({"renderable": card, "chart_png": None})
    assert ok is True
    assert calls == 5


async def test_f05_metrics_and_healthz_http_endpoints(tmp_path: Path) -> None:
    import aiohttp

    from config.settings import Settings
    from utils.container import AppContainer

    s = Settings(
        _env_file=None,
        client_id="cid",
        client_secret="csec",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'f05.db').as_posix()}",
        metrics_enabled=True,
        metrics_http_enabled=True,
        metrics_http_host="127.0.0.1",
        metrics_http_port=0,
    )
    c = AppContainer(s)
    await c.start(with_workers=False)
    try:
        assert c._metrics_port > 0
        base = f"http://127.0.0.1:{c._metrics_port}"
        async with aiohttp.ClientSession() as cli:
            async with cli.get(f"{base}/metrics") as r_m:
                assert r_m.status == 200
                body = await r_m.text()
                assert "stalzone_lots_fetched" in body
                assert "stalzone_rate_tokens_available" in body
            async with cli.get(f"{base}/healthz") as r_h:
                assert r_h.status == 200
                doc = await r_h.json()
                assert doc["ok"] is True
    finally:
        await c.stop()
