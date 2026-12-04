"""Push telegram_bot.py and workers.py above 93% coverage."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.types import Chat, User

from config.artifacts import ArtifactRegistry
from config.seasons import SeasonRegistry
from config.settings import Settings
from database.engine import Database
from database.repositories.misc import DLQRepository
from metrics.metrics import MetricsCollector
from notify.proxy_pool import ProxyRotator
from notify.telegram_bot import build_dispatcher, build_telegram_session
from scanner.workers import config_reload_worker, dlq_replay_worker


async def test_telegram_subscribe_help_and_sessions(tmp_path: Path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'sub.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        (tmp_path / "arts.yaml").write_text(
            "artifacts:\n  - {item_id: 'y5vw', name: 'Скорлупа', tier: 'D'}\n",
            encoding="utf-8",
        )
        s = Settings(
            _env_file=None,
            database_url=db.dsn,
            telegram_subscribe_secret="mysecret",
            telegram_api_base_url="http://localhost:8081",
        )
        sess_direct = build_telegram_session(s, ProxyRotator(""))
        await sess_direct.close()
        sess_http = build_telegram_session(s, ProxyRotator("http://127.0.0.1:8080"))
        await sess_http.close()

        dp = build_dispatcher(
            s,
            SimpleNamespace(
                db=db, notifiers=[], artifacts=ArtifactRegistry(tmp_path / "arts.yaml")
            ),
        )
        handlers = {h.callback.__name__: h.callback for h in dp.message.handlers}
        replies: list[str] = []

        def make_msg(cid: int):
            return SimpleNamespace(
                chat=Chat(id=cid, type="private"),
                from_user=User(id=cid, is_bot=False, first_name="Alice", username="alice"),
                answer=lambda txt, **_kw: replies.append(txt) or asyncio.sleep(0),
                delete=lambda: asyncio.sleep(0),
            )

        await handlers["cmd_subscribe"](make_msg(100), SimpleNamespace(args="wrong"))
        await handlers["cmd_subscribe"](make_msg(100), SimpleNamespace(args="mysecret"))
        await handlers["cmd_subscribe"](make_msg(100), SimpleNamespace(args="mysecret"))
        await handlers["cmd_items"](make_msg(100))
        assert len(replies) >= 3
    finally:
        await db.close()


async def test_dlq_non_dict_payload_and_seasons_hot_reload(tmp_path: Path) -> None:
    db = Database(
        f"sqlite+aiosqlite:///{(tmp_path / 'dlq_arr.db').as_posix()}", run_migrations=True
    )
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            row = await DLQRepository(ses).add("discord", {"x": 1})
            row.payload = "[1, 2, 3]"

        sea_path = tmp_path / "seasons.yaml"
        sea_path.write_text("seasons: []\ncustom_events: []\n", encoding="utf-8")
        sreg = SeasonRegistry(sea_path)
        s = Settings(_env_file=None, database_url=db.dsn, config_reload_interval_sec=0.02)
        metrics = MetricsCollector(enabled=False)
        c = SimpleNamespace(
            db=db,
            settings=s,
            artifacts=None,
            seasons_registry=sreg,
            notifiers=[SimpleNamespace(channel="discord", replay_dlq=AsyncMock())],
            metrics=metrics,
        )
        stop = asyncio.Event()
        t_dlq = asyncio.create_task(dlq_replay_worker(c, stop))
        t_cfg = asyncio.create_task(config_reload_worker(c, stop))
        await asyncio.sleep(0.03)
        sea_path.write_text(
            "seasons:\n  - {name: 'Зима', start: '12-01', end: '02-28'}\ncustom_events: []\n",
            encoding="utf-8",
        )
        os.utime(sea_path, (time.time() + 5, time.time() + 5))
        await asyncio.sleep(0.06)
        stop.set()
        await asyncio.gather(t_dlq, t_cfg)
        async with db.session_ro() as ses:
            assert await DLQRepository(ses).count_pending() == 1
    finally:
        await db.close()
