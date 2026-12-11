"""Comprehensive regression tests for WS-1..WS-11 fixes and N1/N2."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from config.artifacts import ArtifactConfig, ArtifactRegistry
from config.settings import Settings
from database.engine import Database
from database.repositories.history import HistoryRepository
from database.repositories.misc import SentLotsRepository
from models.events import EventType, NotificationEvent
from models.lot import Lot
from notify.discord import DiscordNotifier
from notify.telegram_bot import build_dispatcher
from scanner.engine import AuctionScanner
from scanner.scheduler import WeightedScheduler
from scanner.workers import _publish_events, retention_worker
from scripts.check_no_secrets_or_db import check_staged_paths
from utils.container import AppContainer
from utils.logging_config import _collect_secrets, mask_text


def test_a2_proxy_passwords_collected_and_masked() -> None:
    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        notify_proxy_urls="socks5://user:SuperProxyPass1@127.0.0.1:1081,socks5://u:SecondPass99@127.0.0.1:1082",
    )
    secrets = _collect_secrets(s)
    assert "SuperProxyPass1" in secrets
    assert "SecondPass99" in secrets
    masked = mask_text("proxy error SuperProxyPass1 and SecondPass99", secrets)
    assert "SuperProxyPass1" not in masked
    assert "SecondPass99" not in masked


def test_db20_settings_validator_min_sample_vs_ring_cap() -> None:
    with pytest.raises(ValidationError, match="min_sample_size"):
        Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            min_sample_size=100,
            history_rows_per_item=50,
        )


def test_n1_hot_reload_preserves_dynamic_items_and_icon_overrides(tmp_path: Path) -> None:
    cfg = tmp_path / "artifacts.yaml"
    cfg.write_text(
        'artifacts:\n  - {item_id: "y5vw", name: "Скорлупа", tier: "D"}\n', encoding="utf-8"
    )
    reg = ArtifactRegistry(cfg)
    assert reg.set_icon_category("y5vw", "biochemical") is True
    new_art = ArtifactConfig(item_id="dyn1", name="Новый арт", tier="C")
    assert reg.add(new_art) is True

    sched = WeightedScheduler(reg, base_interval=60.0)
    sched.add(new_art)

    time.sleep(0.02)
    cfg.write_text(
        'artifacts:\n  - {item_id: "y5vw", name: "Скорлупа", tier: "D"}\n'
        '  - {item_id: "rn1z", name: "Опал", tier: "S"}\n',
        encoding="utf-8",
    )
    os.utime(cfg, (time.time() + 2, time.time() + 2))
    assert reg.maybe_reload() is True
    assert reg.get("dyn1") is not None
    assert reg.get("y5vw") is not None
    assert reg.get("y5vw").icon_category == "biochemical"  # type: ignore[union-attr]
    sched.rebuild()
    assert "dyn1" in sched._gen


def test_n2_discord_embed_matches_telegram_card_for_sharpened_lot() -> None:
    s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:", min_sample_size=10)
    discord = DiscordNotifier(s, session=SimpleNamespace())
    lot = Lot(item_id="y5vw", lot_id="1", price=3_000_000.0, quality=4, upgrade=15)
    embed = discord.build_embed(
        lot,
        item_name="Скорлупа",
        avg_price=5_000_000.0,
        next_price=4_500_000.0,
        db_records_count=50,
        has_own_avg=True,
    )
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["Средняя цена (БД)"] == "5 000 000 руб."
    assert "Н/Д" not in fields["Профит от средней (-5%)"]


async def test_a1_per_tier_meta_cooldown(session_factory) -> None:
    class FakeDB:
        def session(self):
            factory = session_factory

            class _CM:
                async def __aenter__(self):
                    self.s = factory()
                    return self.s

                async def __aexit__(self, *a):
                    await self.s.commit()
                    await self.s.close()
                    return False

            return _CM()

    published: list[NotificationEvent] = []

    class FakeBus:
        async def publish(self, ev: NotificationEvent) -> None:
            published.append(ev)

    container = SimpleNamespace(
        db=FakeDB(),
        bus=FakeBus(),
        notifiers=[],
        item_names={"y5vw": "Скорлупа"},
        settings=SimpleNamespace(meta_notify_cooldown_min=180),
    )
    ev_plus0 = NotificationEvent(
        event_type=EventType.DUMP,
        item_id="y5vw",
        title="Dump +0",
        fields={"quality": 4, "upgrade": 0},
    )
    ev_plus15 = NotificationEvent(
        event_type=EventType.DUMP,
        item_id="y5vw",
        title="Dump +15",
        fields={"quality": 4, "upgrade": 15},
    )
    await _publish_events(container, [ev_plus0])
    await _publish_events(container, [ev_plus15])
    await _publish_events(container, [ev_plus0])  # suppressed within cooldown
    assert len(published) == 2


async def test_a4_title_upgrade_heuristic_respects_explicit_ptn(
    session_factory, tmp_path: Path
) -> None:
    s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:", chart_enabled=False)
    reg = ArtifactRegistry(Path("config/artifacts.yaml"))
    from analytics.seasonality import SeasonEngine
    from config.seasons import SeasonRegistry
    from metrics.metrics import MetricsCollector
    from notify.feed import NotificationBus

    lots_payload = [
        {"id": "1", "buyoutPrice": 1000, "title": "Магма +15", "additional": {"qlt": 4, "ptn": 0}},
        {"id": "2", "buyoutPrice": 1000, "title": "Скорлупа +15", "additional": {"qlt": 4}},
        {"id": "3", "buyoutPrice": 1000, "title": "Артефакт +5 заряд", "additional": {"qlt": 4}},
    ]
    client = SimpleNamespace(get_lots=lambda *_a, **_kw: asyncio.sleep(0, result=lots_payload))
    db = SimpleNamespace(session=lambda: session_factory())
    scanner = AuctionScanner(
        settings=s,
        db=db,  # type: ignore[arg-type]
        client=client,  # type: ignore[arg-type]
        registry=reg,
        seasons=SeasonEngine(SeasonRegistry(Path("config/seasons.yaml"))),
        bus=NotificationBus(db),  # type: ignore[arg-type]
        metrics=MetricsCollector(enabled=False),
    )
    await scanner.scan_item("y5vw")
    upgrades = [lot.upgrade for lot in scanner.market_lots["y5vw"]]
    assert upgrades == [0, 15, 0]


async def test_db15_and_a7_dsn_forms_and_dispose_on_failure(tmp_path: Path) -> None:
    db_mem = Database("sqlite+aiosqlite:///:memory:", run_migrations=False)
    await db_mem.connect()
    await db_mem.close()

    nested = tmp_path / "sub1" / "sub2" / "test.db"
    db_file = Database(f"sqlite+aiosqlite:///{nested.as_posix()}", run_migrations=False)
    await db_file.connect()
    assert nested.parent.exists()
    await db_file.close()

    uri_file = tmp_path / "uri_test.db"
    db_uri = Database(
        f"sqlite+aiosqlite:///file:{uri_file.as_posix()}?mode=rwc&uri=true", run_migrations=False
    )
    await db_uri.connect()
    await db_uri.close()

    # Parallel connect() does not conflict on DDL (DB-03a)
    par_path = tmp_path / "parallel.db"
    d1 = Database(f"sqlite+aiosqlite:///{par_path.as_posix()}", run_migrations=True)
    d2 = Database(f"sqlite+aiosqlite:///{par_path.as_posix()}", run_migrations=True)
    await asyncio.gather(d1.connect(), d2.connect())
    await asyncio.gather(d1.close(), d2.close())

    from unittest.mock import patch

    class _FailCM:
        async def __aenter__(self):
            raise OSError("conn refused postgresql+asyncpg://u:TopSecretPass@127.0.0.1:1/db")

        async def __aexit__(self, *a):
            return False

    class _FakeEng:
        def __init__(self):
            self.disposed = False

        def connect(self):
            return _FailCM()

        async def dispose(self):
            self.disposed = True

    fake_eng = _FakeEng()
    bad_db = Database("postgresql+asyncpg://u:TopSecretPass@127.0.0.1:1/db", run_migrations=False)
    t0 = time.monotonic()
    with (
        patch("database.engine.create_async_engine", return_value=fake_eng),
        pytest.raises(RuntimeError) as exc_info,
    ):
        await bad_db.connect(retries=2, delay=0.05)
    elapsed = time.monotonic() - t0
    assert fake_eng.disposed is True
    assert bad_db.engine is None
    assert "TopSecretPass" not in str(exc_info.value)
    assert elapsed < 1.0


async def test_a5_container_session_trust_env_false(tmp_path: Path) -> None:
    s = Settings(
        _env_file=None,
        client_id="cid",
        client_secret="csec",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'a5.db').as_posix()}",
        metrics_enabled=False,
    )
    c = AppContainer(s)
    await c.start(with_workers=False)
    try:
        assert c.session is not None
        assert c.session.trust_env is False
    finally:
        await c.stop()


async def test_c4_d12_unsubscribe_all_branches(session_factory) -> None:
    from aiogram.types import Chat

    from database.repositories.telegram import TelegramSubscriberRepository

    async with session_factory() as ses:
        await TelegramSubscriberRepository(ses).add(101)
        await ses.commit()

    class FakeDB:
        def session(self):
            factory = session_factory

            class _CM:
                async def __aenter__(self):
                    self.s = factory()
                    return self.s

                async def __aexit__(self, *a):
                    await self.s.commit()
                    await self.s.close()
                    return False

            return _CM()

    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        telegram_chat_ids="202",
    )
    dp = build_dispatcher(s, SimpleNamespace(db=FakeDB(), notifiers=[]))
    unsub = next(
        h.callback for h in dp.message.handlers if h.callback.__name__ == "cmd_unsubscribe"
    )

    async def call_unsub(cid: int) -> str:
        replies: list[str] = []
        msg = SimpleNamespace(
            chat=Chat(id=cid, type="private"),
            answer=lambda txt, **_kw: replies.append(txt) or asyncio.sleep(0),
        )
        await unsub(msg)
        return replies[0]

    assert "отписаны" in await call_unsub(101)
    assert "TELEGRAM_CHAT_IDS" in await call_unsub(202)
    assert "не был подписан" in await call_unsub(303)


def test_precommit_blocks_db_and_backups() -> None:
    errs = check_staged_paths(["data/stalzone.db", "data/stalzone.db-wal", "foo.bak", "README.md"])
    assert len(errs) == 3


@pytest.mark.slow
async def test_db06_sqlite_concurrent_writers_zero_locked_errors(tmp_path: Path) -> None:
    db_file = tmp_path / "stress.db"
    from metrics.metrics import MetricsCollector

    m = MetricsCollector(enabled=False)
    db = Database(f"sqlite+aiosqlite:///{db_file.as_posix()}", run_migrations=True, metrics=m)
    await db.connect()
    errors: list[Exception] = []
    stop = asyncio.Event()

    async def writer(worker_id: int) -> None:
        i = 0
        while not stop.is_set():
            try:
                async with db.session(write=True) as ses:
                    repo = HistoryRepository(ses, rows_per_item=50)
                    await repo.bulk_insert(
                        [
                            {
                                "item_id": "y5vw",
                                "quality": 4,
                                "upgrade": 0,
                                "price": float(1000 + worker_id * 10000 + i),
                                "created_at": "2026-12-01T12:00:00Z",
                            }
                        ]
                    )
                    await SentLotsRepository(ses).try_claim(f"sig-{worker_id}-{i}", "y5vw", 1000.0)
                i += 1
            except Exception as exc:
                errors.append(exc)
            await asyncio.sleep(0.005)

    ret_container = SimpleNamespace(
        db=db,
        settings=Settings(
            _env_file=None,
            database_url=db.dsn,
            history_rows_per_item=50,
            history_retention_days=90,
        ),
    )
    tasks = [asyncio.create_task(writer(w)) for w in range(8)]
    ret_task = asyncio.create_task(retention_worker(ret_container, stop))
    await asyncio.sleep(float(os.environ.get("STRESS_SECONDS", "3.0")))
    stop.set()
    await asyncio.gather(*tasks, ret_task)
    await db.close()
    assert errors == []
    assert m.get("db_write_tx_duration_ms") < 1000.0
    assert m.get("slow_write_tx") == 0.0


async def test_mask_text_tg_discord_and_scan_db_secrets(tmp_path: Path) -> None:
    from database.engine import Database
    from database.repositories.misc import DLQRepository, MetaStateRepository
    from scripts.scan_db_secrets import scan_db

    fake_tg = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    fake_wh = "https://discord.com" + "/api/webhooks/123456789/abcdef_token1234567890"
    masked = mask_text(f"err {fake_tg} and {fake_wh}")
    assert fake_tg not in masked
    assert fake_wh not in masked
    assert "***" in masked

    db_file = tmp_path / "sec_scan.db"
    db = Database(f"sqlite+aiosqlite:///{db_file.as_posix()}", run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            await DLQRepository(ses).add("discord", {"url": fake_wh})
            await MetaStateRepository(ses).set("k_tok", fake_tg)
        counts = await scan_db(db.dsn)
        assert counts["dlq"]["discord_webhook"] == 1
        assert counts["meta_state"]["telegram_token"] == 1
    finally:
        await db.close()
