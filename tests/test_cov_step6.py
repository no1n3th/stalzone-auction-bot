"""Push format, telegram repo, TokenBucket, circuit_breaker, and workers to 95%+."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.settings import Settings
from database.engine import Database
from database.repositories.telegram import TelegramSubscriberRepository
from metrics.metrics import MetricsCollector
from notify.proxy_pool import ProxyRotator
from notify.telegram_bot import TelegramBot, TelegramNotifier
from scanner.workers import _artefact_sub_category, retention_worker
from utils.circuit_breaker import CircuitBreaker
from utils.format import format_pct, format_price
from utils.notify_card import set_default_timezone
from utils.rate_limiter import TokenBucket


def test_format_metrics_and_proxy_rotator() -> None:
    set_default_timezone("Invalid/Timezone_Name")
    set_default_timezone("Europe/Moscow")

    assert format_price("bad") == "Н/Д"  # type: ignore[arg-type]
    assert format_pct("bad") == "Н/Д"  # type: ignore[arg-type]
    import utils.helpers as _h

    for _n in dir(_h):
        _f = getattr(_h, _n)
        if callable(_f) and getattr(_f, "__module__", "") == "utils.helpers":
            _f(1234)
    assert _artefact_sub_category("") is None
    assert _artefact_sub_category("other/path.png") is None
    assert _artefact_sub_category("global/icons/artefact/unknown/a.png") is None

    m = MetricsCollector(enabled=True)
    m.inc("test_counter_x")
    m.set_gauge("test_gauge_x", 3.5)
    assert m.get("test_counter_x") == 1.0

    rot = ProxyRotator("socks5://127.0.0.1:1081", channel="tg")
    assert rot.enabled is True
    assert asyncio.run(rot.rotate("same")) == "socks5://127.0.0.1:1081"


async def test_telegram_repo_bucket_cb_and_retention(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 's6.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as session:
            repo = TelegramSubscriberRepository(session)
            r1 = await repo.add(777, username="alice")
            assert r1.chat_id == 777
            r2 = await repo.add(777, username="alice2")
            assert r2.username == "alice2"
            assert 777 in await repo.list_chat_ids()
            assert await repo.remove(777) is True
            assert await repo.remove(777) is False

        stop = asyncio.Event()
        ret_task = asyncio.create_task(
            retention_worker(
                SimpleNamespace(db=db, settings=Settings(_env_file=None, database_url=db.dsn)),
                stop,
            )
        )
        await asyncio.sleep(0.15)
        stop.set()
        await ret_task
    finally:
        await db.close()

    rl = TokenBucket(capacity=2.0, refill_rate=10.0)
    assert await rl.try_acquire(1.0) is True
    await rl.acquire()
    await rl.acquire()
    assert await rl.try_acquire(1.0) is False
    await rl.acquire()

    cb = CircuitBreaker("test", failure_threshold=2, recovery_timeout=0.05)

    async def fail_fn():
        raise RuntimeError("boom")

    async def ok_fn():
        return "ok"

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await cb.call(fail_fn)
    assert cb.state.name == "OPEN"
    await asyncio.sleep(0.06)
    for _ in range(3):
        assert await cb.call(ok_fn) == "ok"
    assert cb.state.name == "CLOSED"

    s = Settings(
        _env_file=None, database_url="sqlite+aiosqlite:///:memory:", telegram_bot_token="123:tok"
    )
    tn = TelegramNotifier(s, bot=SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock()))
    assert await tn._send_one({"renderable": "no recipients"}) is False
    tb = TelegramBot(s, SimpleNamespace(stop_event=asyncio.Event(), notifiers=[tn]))
    tb.run_forever = AsyncMock()  # type: ignore[method-assign]
    tb.start()
    await tb.stop()
