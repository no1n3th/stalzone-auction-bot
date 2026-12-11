"""Golden regression suite for _robust_avg (>=30 cases, DB-19 / G5-6) and Round 2 regressions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from database.repositories.history import _robust_avg

_GOLDEN_PATH = Path(__file__).resolve().parent / "golden" / "robust_avg.json"
GOLDEN_CASES: list[tuple[list[float], list[int] | None, float | None]] = [
    (row["prices"], row["amounts"], row["expected"])
    for row in json.loads(_GOLDEN_PATH.read_text(encoding="utf-8"))
]


@pytest.mark.parametrize("prices,amounts,expected", GOLDEN_CASES)
def test_db19_robust_avg_golden(
    prices: list[float], amounts: list[int] | None, expected: float | None
) -> None:
    assert _robust_avg(prices, amounts) == expected


async def test_n3_container_start_discord_only(tmp_path) -> None:
    from config.settings import Settings
    from utils.container import AppContainer

    s = Settings(
        _env_file=None,
        client_id="cid",
        client_secret="csec",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'n3_disc.db').as_posix()}",
        discord_webhook_url="https://discord.com",
        telegram_bot_token="",
        metrics_enabled=False,
    )
    c = AppContainer(s)
    await c.start(with_workers=False)
    try:
        assert len(c.notifiers) == 1
        assert c.notifiers[0].channel == "discord"
        assert c.notifiers[0].item_names == c.item_names
    finally:
        await c.stop()


async def test_n4_monotonic_min_samples_default_zero_and_threshold(session) -> None:
    from config.settings import Settings
    from database.repositories.history import HistoryRepository

    s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:")
    assert s.monotonic_min_samples == s.min_sample_size == 10
    assert (
        Settings(
            _env_file=None, database_url="sqlite+aiosqlite:///:memory:", monotonic_min_samples=0
        ).monotonic_min_samples
        == 0
    )

    repo = HistoryRepository(session)
    for p in (1000.0, 1020.0, 980.0, 1010.0):
        await repo.add_sale("m_item", 4, 0, p)
    await repo.add_sale("m_item", 4, 15, 300.0)

    # Default (0): single +15 clips +0 down to 300
    c0 = await repo.get_price_cache("m_item")
    assert c0[(4, 0)] == pytest.approx(300.0)

    # Threshold 50: single +15 does NOT clip +0
    c50 = await repo.get_price_cache("m_item", monotonic_min_samples=50)
    assert c50[(4, 0)] == pytest.approx(1002.5)


async def test_n5_validate_history_row_bool_and_fractional_prices(session) -> None:
    from datetime import UTC, datetime

    from database.repositories.history import HistoryRepository, validate_history_row

    ts = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    assert validate_history_row("y5vw", 4, 0, 100.4, 1, ts) is True

    repo = HistoryRepository(session)
    inserted = await repo.bulk_insert(
        [
            {"item_id": "y5vw", "quality": 4, "upgrade": 0, "price": 100.4, "created_at": ts},
            {"item_id": "y5vw", "quality": 4, "upgrade": 0, "price": 100.6, "created_at": ts},
        ]
    )
    assert inserted == 2
    assert await repo.sample_size("y5vw", 4, 0) == 2


async def test_n6_wrap_season_no_january_duplicate_and_current_end() -> None:
    from datetime import date

    from analytics.seasonality import SeasonEngine
    from config.seasons import SeasonConfig, SeasonRegistry
    from models.events import EventType

    winter = SeasonConfig(
        name="winter", start="12-01", end="02-28", active=True, item_ids=("rn1z",)
    )
    assert winter.current_start(date(2027, 1, 10)) == date(2026, 12, 1)
    assert winter.current_end(date(2027, 1, 10)) == date(2027, 2, 28)

    reg = SeasonRegistry.__new__(SeasonRegistry)
    reg._seasons = [winter]
    engine = SeasonEngine(reg, prewarn_days=7)

    class MemStore:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}

        async def get(self, key: str) -> str | None:
            return self.data.get(key)

        async def set(self, key: str, value: str) -> None:
            self.data[key] = value

        async def delete(self, key: str) -> None:
            self.data.pop(key, None)

        async def keys_with_prefix(self, prefix: str):
            return {k for k in self.data if k.startswith(prefix)}

    store = MemStore()
    ev_dec = await engine.check_transitions(store, day=date(2026, 12, 1))
    assert [e.event_type for e in ev_dec] == [EventType.SEASON_START]

    ev_jan = await engine.check_transitions(store, day=date(2027, 1, 10))
    assert ev_jan == []

    ev_mar = await engine.check_transitions(store, day=date(2027, 3, 5))
    assert [e.event_type for e in ev_mar] == [EventType.SEASON_END]
    ev_mar2 = await engine.check_transitions(store, day=date(2027, 3, 6))
    assert ev_mar2 == []


def test_n8_atomic_reload_preserves_dynamic_on_duplicate_yaml(tmp_path) -> None:
    import os
    import time

    from config.artifacts import ArtifactConfig, ArtifactRegistry

    cfg = tmp_path / "artifacts.yaml"
    cfg.write_text(
        'artifacts:\n  - {item_id: "y5vw", name: "Скорлупа", tier: "D"}\n', encoding="utf-8"
    )
    reg = ArtifactRegistry(cfg)
    assert reg.add(ArtifactConfig(item_id="dyn_keep", name="Дин", tier="C")) is True

    # Broken YAML with duplicate item_id must NOT evict dyn_keep from _dynamic
    cfg.write_text(
        "artifacts:\n"
        '  - {item_id: "dyn_keep", name: "Дин", tier: "C"}\n'
        '  - {item_id: "dup1", name: "A", tier: "D"}\n'
        '  - {item_id: "dup1", name: "B", tier: "D"}\n',
        encoding="utf-8",
    )
    os.utime(cfg, (time.time() + 2, time.time() + 2))
    with pytest.raises(ValueError, match="duplicate"):
        reg.maybe_reload()

    # Next valid reload without dyn_keep in YAML must still preserve dyn_keep
    cfg.write_text(
        'artifacts:\n  - {item_id: "y5vw", name: "Скорлупа", tier: "D"}\n', encoding="utf-8"
    )
    os.utime(cfg, (time.time() + 4, time.time() + 4))
    assert reg.maybe_reload() is True
    assert reg.get("dyn_keep") is not None


async def test_n9_db07_net_history_metric_and_zero_sql_on_repeat_sync(tmp_path) -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy import event

    from config.settings import Settings
    from database.engine import Database
    from database.repositories.history import HistoryRepository
    from metrics.metrics import MetricsCollector
    from scanner.workers import history_sync_worker

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'n9.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        base = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
        async with db.session(write=True) as ses:
            repo = HistoryRepository(ses, rows_per_item=3)
            # Fill 3 rows, then insert 2 newer -> 2 inserted, 2 evicted -> net == 0
            await repo.bulk_insert(
                [
                    {
                        "item_id": "y5vw",
                        "quality": 4,
                        "upgrade": 0,
                        "price": 100.0 + i,
                        "created_at": base + timedelta(minutes=i),
                    }
                    for i in range(3)
                ]
            )
            inserted, evicted = await repo.bulk_insert_net(
                [
                    {
                        "item_id": "y5vw",
                        "quality": 4,
                        "upgrade": 0,
                        "price": 200.0 + i,
                        "created_at": base + timedelta(minutes=10 + i),
                    }
                    for i in range(2)
                ]
            )
            assert (inserted, evicted) == (2, 2)

        # Repeat sync of same 200 items via history_sync_worker -> 0 INSERT and 0 DELETE
        raw_200 = [
            {
                "price": 5000.0 + i,
                "amount": 1,
                "time": (base + timedelta(hours=1, seconds=i)).isoformat(),
                "additional": {"qlt": 4, "ptn": 0},
            }
            for i in range(200)
        ]
        s = Settings(
            _env_file=None,
            database_url=db.dsn,
            history_rows_per_item=200,
            history_sync_interval_sec=3600.0,
        )
        metrics = MetricsCollector(enabled=False)
        c = SimpleNamespace(
            db=db,
            settings=s,
            artifacts=SimpleNamespace(ids=lambda: ["y5vw"]),
            client=SimpleNamespace(get_history=AsyncMock(return_value=raw_200)),
            metrics=metrics,
        )
        stop = asyncio.Event()
        t = asyncio.create_task(history_sync_worker(c, stop))
        await asyncio.sleep(0.5)
        stop.set()
        await t
        assert metrics.get("history_rows") == 197.0

        sql_log: list[str] = []
        assert db.engine is not None

        def _on_sql(_conn, _cursor, statement, *_args):
            upper = statement.lstrip().upper()
            if upper.startswith(("INSERT", "DELETE")):
                sql_log.append(upper)

        event.listen(db.engine.sync_engine, "before_cursor_execute", _on_sql)
        try:
            stop2 = asyncio.Event()
            t2 = asyncio.create_task(history_sync_worker(c, stop2))
            await asyncio.sleep(0.5)
            stop2.set()
            await t2
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", _on_sql)

        assert sql_log == []
        assert metrics.get("history_rows") == 197.0
    finally:
        await db.close()


async def test_n10_db06_writers_use_write_flag_and_batched_retention(tmp_path) -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from config.settings import Settings
    from database.engine import Database
    from database.repositories.history import HistoryRepository
    from models.events import EventType, NotificationEvent
    from notify.feed import NotificationBus
    from scanner.providers import DbMetaStateStore
    from scanner.workers import retention_worker

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'n10.db').as_posix()}", run_migrations=True)
    await db.connect()
    flags: list[bool] = []
    orig = db.session

    def spy(*, write: bool = False):
        flags.append(write)
        return orig(write=write)

    db.session = spy  # type: ignore[method-assign]
    try:
        await NotificationBus(db).publish(
            NotificationEvent(event_type=EventType.LOT, item_id="y5vw", title="T")
        )
        st = DbMetaStateStore(db)
        await st.set("k1", "v1")
        await st.delete("k1")
        assert flags == [True, True, True]

        old_dt = datetime.now(UTC) - timedelta(days=120)
        async with orig(write=True) as ses:
            await HistoryRepository(ses, rows_per_item=5000).bulk_insert(
                [
                    {
                        "item_id": "y5vw",
                        "quality": 4,
                        "upgrade": 0,
                        "price": 100.0 + i,
                        "created_at": old_dt,
                    }
                    for i in range(2500)
                ]
            )
        flags.clear()
        stop = asyncio.Event()
        s = Settings(_env_file=None, database_url=db.dsn, history_retention_days=90)
        t = asyncio.create_task(retention_worker(SimpleNamespace(db=db, settings=s), stop))
        await asyncio.sleep(0.4)
        stop.set()
        await t
        assert len(flags) >= 6 and all(flags)
    finally:
        await db.close()


async def test_db09_robust_windows_flag_off_vs_on(session) -> None:
    from datetime import UTC, datetime, timedelta

    from config.settings import Settings
    from database.repositories.history import HistoryRepository

    s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:")
    assert s.analytics_use_robust_windows is False

    repo = HistoryRepository(session)
    now = datetime.now(UTC)
    for i, (p, amt) in enumerate([(100.0, 2), (105.0, 1), (95.0, 1), (5000.0, 1)]):
        await repo.add_sale("r_win", 4, 0, p, amount=amt, created_at=now - timedelta(minutes=i + 1))

    # Flag OFF -> legacy SQL avg includes 5000x outlier
    avg_off = await repo.window_avg("r_win", 4, 0, hours=24, use_robust=False)
    assert avg_off is not None and avg_off > 1000.0

    # Flag ON -> outlier clipped, weighted avg by amount: (100*2 + 105*1 + 95*1) / 4 = 100.0
    avg_on = await repo.window_avg("r_win", 4, 0, hours=24, use_robust=True)
    assert avg_on == pytest.approx(100.0)
    spread_on = await repo.window_spread_pct("r_win", 4, 0, hours=24, use_robust=True)
    assert spread_on == pytest.approx(10.0)


async def test_n14_and_013_drop_guard(tmp_path) -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text, update

    from database.engine import Database
    from database.orm import DLQRow
    from database.repositories.misc import DLQRepository

    db_path = tmp_path / "n14.db"
    db = Database(f"sqlite+aiosqlite:///{db_path.as_posix()}", run_migrations=True)
    await db.connect()
    try:
        async with db.session(write=True) as ses:
            repo = DLQRepository(ses)
            r = await repo.add("discord", {"x": 1})
            # Created 20 days ago, died today -> must NOT be deleted by cleanup_dead(14)
            await ses.execute(
                update(DLQRow)
                .where(DLQRow.id == r.id)
                .values(created_at=datetime.now(UTC) - timedelta(days=20))
            )
            await repo.mark_dead(r.id, last_error="boom")
            assert await repo.cleanup_dead(older_than_days=14) == 0
            assert await repo.count_dead() == 1
    finally:
        await db.close()

    # 013_drop_guard fails fast if legacy table is non-empty at rev 010
    g_path = tmp_path / "guard.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{g_path.as_posix()}")
    await asyncio.to_thread(command.upgrade, cfg, "010_sent_lots_queued")
    eng = create_engine(f"sqlite:///{g_path.as_posix()}")
    with eng.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO audit_log (username, action, details, created_at) VALUES ('u','a','d','2026-12-01')"
            )
        )
    eng.dispose()
    with pytest.raises(RuntimeError, match=r"011_drop_unused|013_drop_guard"):
        await asyncio.to_thread(command.upgrade, cfg, "head")


def test_c3_d1_d6_n12_n13_hygiene_and_edge_cases() -> None:
    import inspect

    from scanner.filters import ScanContext
    from scripts.check_no_secrets_or_db import check_staged_paths
    from utils import chart as chart_mod
    from utils.logging_config import mask_url_credentials
    from utils.notify_card import build_lot_card_fields, normalize_icon_url

    assert "finally:" not in inspect.getsource(chart_mod.render_price_chart)
    assert ScanContext.__dataclass_fields__["min_sample_size"].default == 10
    assert "p/a/ss" not in mask_url_credentials("socks5://user:p/a/ss@127.0.0.1:1081")
    assert check_staged_paths(["foo.bak2"]) == ["blocked db/backup file: foo.bak2"]
    legacy_amulet = "/".join(["https:", "", "stalzone.com", "items", "icons", "amulet", "y5vw.png"])
    assert normalize_icon_url(legacy_amulet, "y5vw").endswith(
        "/global/icons/artefact/biochemical/y5vw.png"
    )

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
            db_records_count=7,
            has_own_avg=False,
            min_sample_size=10,
        )
    }
    assert fields["Средняя цена (БД)"] == "Н/Д (база: 7/10)"
    fields_no_min = {
        f["name"]: f["value"]
        for f in build_lot_card_fields(
            item_name="X",
            upgrade=7,
            quality=2,
            price=500.0,
            next_price=None,
            avg_price=1000.0,
            fee_pct=5.0,
            db_records_count=7,
            has_own_avg=False,
            min_sample_size=None,
        )
    }
    assert fields_no_min["Средняя цена (БД)"] == "Н/Д (база: 7 шт.)"


def test_n7_b4_b5_supply_chain_and_docker_configs() -> None:
    from pathlib import Path

    lock = Path("requirements.lock").read_text(encoding="utf-8")
    assert "--hash=sha256:" in lock
    df = Path("Dockerfile").read_text(encoding="utf-8")
    assert "FROM python@sha256:" in df
    assert "--require-hashes -r requirements.lock" in df
    assert 'ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]' in df
    ep = Path("docker/entrypoint.sh").read_text(encoding="utf-8")
    assert "DB_PASSWORD_FILE" in ep and "exec python main.py" in ep
    import re

    import yaml

    pc_doc = yaml.safe_load(Path(".pre-commit-config.yaml").read_text(encoding="utf-8"))
    remote_repos = [r["repo"] for r in pc_doc["repos"] if r["repo"] != "local"]
    assert all(re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", u) for u in remote_repos)
    hook_ids = [h["id"] for r in pc_doc["repos"] for h in r["hooks"]]
    assert "ruff-format" not in hook_ids and "black" in hook_ids


async def test_n11_and_b2_repo_and_schema_drift(tmp_path) -> None:
    import asyncio

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    import database.repositories.telegram as tg_repo_mod
    from tests.test_migrations_e2e import _strict_schema_diffs

    # N11: TelegramSubscriberRepository was NOT mutated globally
    assert hasattr(tg_repo_mod.TelegramSubscriberRepository, "list_chat_ids")

    # B2 red-drift detection: artificial extra index must be caught by _strict_schema_diffs
    drift_db = tmp_path / "drift.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{drift_db.as_posix()}")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    eng = create_engine(f"sqlite:///{drift_db.as_posix()}")
    with eng.begin() as conn:
        conn.execute(text("CREATE INDEX ix_artificial_drift ON notifications (item_id)"))
    eng.dispose()
    assert _strict_schema_diffs(f"sqlite:///{drift_db.as_posix()}") != []


async def test_b6_meta_worker_single_group_by_per_item(tmp_path) -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from sqlalchemy import event

    from analytics.seasonality import SeasonEngine
    from config.artifacts import ArtifactRegistry
    from config.seasons import SeasonRegistry
    from config.settings import Settings
    from database.engine import Database
    from database.repositories.history import HistoryRepository
    from metrics.metrics import MetricsCollector
    from models.lot import Lot
    from notify.feed import NotificationBus
    from scanner.workers import meta_monitor_worker

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'b6.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        now = datetime.now(UTC)
        async with db.session(write=True) as ses:
            hrepo = HistoryRepository(ses, rows_per_item=50)
            for u in (0, 10, 15):
                for i in range(12):
                    await hrepo.add_sale(
                        "rn1z", 4, u, 1000.0 + u * 100, created_at=now - timedelta(hours=i + 1)
                    )
        (tmp_path / "arts.yaml").write_text(
            "artifacts:\n  - {item_id: 'rn1z', name: '????', tier: 'S', min_quality: 4}\n",
            encoding="utf-8",
        )
        reg = ArtifactRegistry(tmp_path / "arts.yaml")
        s = Settings(
            _env_file=None,
            database_url=db.dsn,
            meta_monitor_enabled=True,
            season_notifications_enabled=False,
            meta_check_interval_sec=3600.0,
        )
        group_by_selects: list[str] = []
        assert db.engine is not None

        def _on_sql(_c, _cur, stmt, *_a):
            up = stmt.lstrip().upper()
            if "AUCTION_HISTORY" in up and up.startswith("SELECT") and "GROUP BY" in up:
                group_by_selects.append(stmt)

        event.listen(db.engine.sync_engine, "before_cursor_execute", _on_sql)
        try:
            stop = asyncio.Event()
            c = SimpleNamespace(
                db=db,
                settings=s,
                artifacts=reg,
                seasons=SeasonEngine(SeasonRegistry(tmp_path / "none.yaml")),
                scanner=SimpleNamespace(
                    market_lots={
                        "rn1z": [
                            Lot(item_id="rn1z", lot_id="l1", price=900.0, quality=4, upgrade=0),
                            Lot(item_id="rn1z", lot_id="l2", price=1800.0, quality=4, upgrade=10),
                        ]
                    }
                ),
                bus=NotificationBus(db),
                notifiers=[],
                metrics=MetricsCollector(enabled=False),
                item_names={"rn1z": "????"},
            )
            t = asyncio.create_task(meta_monitor_worker(c, stop))
            await asyncio.sleep(0.25)
            stop.set()
            await t
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", _on_sql)
        assert len(group_by_selects) == 1
    finally:
        await db.close()


async def test_db13_concurrent_market_snapshot_replace(tmp_path) -> None:
    import asyncio

    from database.engine import Database
    from database.repositories.misc import MarketRepository

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'db13.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:

        async def _snap(price: float) -> None:
            async with db.session(write=True) as ses:
                await MarketRepository(ses).replace_for_item(
                    "rn1z", [{"quality": 4, "upgrade": 0, "min_price": price, "lots_count": 1}]
                )

        await asyncio.gather(_snap(1000.0), _snap(950.0))
        async with db.session_ro() as ses:
            assert len(await MarketRepository(ses).all_for_item("rn1z")) == 1
    finally:
        await db.close()


async def test_n2_scan_item_discord_telegram_field_parity(tmp_path) -> None:
    import json as _json
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from analytics.seasonality import SeasonEngine
    from config.artifacts import ArtifactRegistry
    from config.seasons import SeasonRegistry
    from config.settings import Settings
    from database.engine import Database
    from database.repositories.history import HistoryRepository
    from metrics.metrics import MetricsCollector
    from notify.discord import DiscordNotifier
    from notify.feed import NotificationBus
    from notify.telegram_bot import TelegramNotifier
    from scanner.engine import AuctionScanner

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'n2.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        now = datetime.now(UTC)
        async with db.session(write=True) as ses:
            hrepo = HistoryRepository(ses, rows_per_item=50)
            for i in range(12):
                await hrepo.add_sale("rn1z", 4, 10, 2000.0, created_at=now - timedelta(hours=i + 1))
        (tmp_path / "arts.yaml").write_text(
            "artifacts:\n  - {item_id: 'rn1z', name: '????', tier: 'S', min_quality: 4}\n",
            encoding="utf-8",
        )
        reg = ArtifactRegistry(tmp_path / "arts.yaml")
        s = Settings(
            _env_file=None,
            database_url=db.dsn,
            min_sample_size=10,
            min_profit_rub=0.0,
            min_lot_price_rub=0.0,
            chart_enabled=False,
        )
        disc = DiscordNotifier(s, session=SimpleNamespace())
        tg = TelegramNotifier(s, bot=SimpleNamespace())
        raw_lots = [
            {"id": "par-1", "buyoutPrice": 500.0, "amount": 1, "additional": {"qlt": 4, "ptn": 10}},
            {
                "id": "par-2",
                "buyoutPrice": 1800.0,
                "amount": 1,
                "additional": {"qlt": 4, "ptn": 10},
            },
        ]
        scanner = AuctionScanner(
            settings=s,
            db=db,
            client=SimpleNamespace(get_lots=AsyncMock(return_value=raw_lots)),  # type: ignore[arg-type]
            registry=reg,
            seasons=SeasonEngine(SeasonRegistry(tmp_path / "none.yaml")),
            bus=NotificationBus(db),
            metrics=MetricsCollector(enabled=False),
            notifiers=[disc, tg],
        )
        assert await scanner.scan_item("rn1z") is True
        await scanner.drain()
        d_pairs = [(f["name"], f["value"]) for f in disc.queue.get_nowait()["embed"]["fields"]]
        t_pairs = [
            (f["name"], f["value"])
            for f in _json.loads(tg.queue.get_nowait()["renderable"])["fields"]
        ]
        assert len(d_pairs) == 9 and d_pairs == t_pairs
    finally:
        await db.close()


async def test_a1_dip_buy_duplicate_suppression(tmp_path) -> None:
    import asyncio
    from types import SimpleNamespace

    from analytics.seasonality import SeasonEngine
    from config.artifacts import ArtifactRegistry
    from config.seasons import SeasonRegistry
    from config.settings import Settings
    from database.engine import Database
    from metrics.metrics import MetricsCollector
    from models.lot import Lot
    from notify.feed import NotificationBus
    from scanner.engine import AuctionScanner

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'a1.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        (tmp_path / "arts.yaml").write_text(
            "artifacts:\n  - {item_id: 'rn1z', name: '????', tier: 'S', min_quality: 4}\n",
            encoding="utf-8",
        )
        reg = ArtifactRegistry(tmp_path / "arts.yaml")
        s_sea = Settings(
            _env_file=None,
            database_url=db.dsn,
            season_notifications_enabled=True,
            chart_enabled=False,
        )
        seasons = SeasonEngine(SeasonRegistry(tmp_path / "sea.yaml"))
        seasons.is_seasonal = lambda *_a, **_kw: True  # type: ignore[method-assign]
        seasons.seasons_for = lambda *_a, **_kw: [  # type: ignore[method-assign]
            SimpleNamespace(name="winter", current_start=lambda d: d)
        ]
        metrics = MetricsCollector(enabled=False)
        scanner = AuctionScanner(
            settings=s_sea,
            db=db,
            client=SimpleNamespace(),  # type: ignore[arg-type]
            registry=reg,
            seasons=seasons,
            bus=NotificationBus(db),
            metrics=metrics,
            preseason_provider=SimpleNamespace(
                avg_before=lambda *_a, **_kw: asyncio.sleep(0, result=1000.0)
            ),
        )
        lots = [Lot(item_id="rn1z", price=500.0, quality=4, upgrade=0)]
        await scanner._check_dip_buy("rn1z", lots)
        await scanner._check_dip_buy("rn1z", lots)
        assert metrics.get("seasonal_events") == 1.0
    finally:
        await db.close()


def test_g6_env_example_covers_all_settings_fields() -> None:
    from pathlib import Path

    from config.settings import Settings

    env_text = Path(".env.example").read_text(encoding="utf-8")
    present_keys: set[str] = set()
    for raw in env_text.splitlines():
        line = raw.lstrip("# ").strip()
        if "=" in line and not line.startswith("="):
            k = line.split("=", 1)[0].strip()
            if k.isupper():
                present_keys.add(k)
    expected_keys = {name.upper() for name in Settings.model_fields}
    missing = expected_keys - present_keys
    assert missing == set(), f"Missing keys in .env.example: {sorted(missing)}"


def test_new2_new5_new7_entrypoint_and_secrets_hook() -> None:
    import os
    import subprocess
    import sys
    from pathlib import Path

    from config.settings import ConfigurationError, Settings
    from scripts.check_no_secrets_or_db import check_staged_paths
    from utils.notify_card import normalize_icon_url

    ep = Path("docker/entrypoint.sh").read_text(encoding="utf-8")
    assert "\r\n" not in ep
    assert "urllib.parse" in ep and "quote(" in ep and '\\"' not in ep
    assert "non-PostgreSQL" in ep and "not found" in ep
    py_block = ep.split("python - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    env_test = dict(
        os.environ, DB_PASS="p@ss:w/o#r?d", DB_USER="u", DB_HOST="db", DB_PORT="5432", DB_NAME="s"
    )
    out = subprocess.check_output([sys.executable, "-c", py_block], env=env_test, text=True).strip()
    assert out == "postgresql+asyncpg://u:p%40ss%3Aw%2Fo%23r%3Fd@db:5432/s"

    # NEW-5: default settings without credentials fail fast (not silent demo mode)
    from config.settings import DEFAULT_BASE_API_URL, DEMO_BASE_API_URL

    assert DEFAULT_BASE_API_URL != DEMO_BASE_API_URL
    s_default = Settings(
        _env_file=None, base_api_url=DEFAULT_BASE_API_URL, client_id="", client_secret=""
    )
    with pytest.raises(ConfigurationError):
        s_default.validate_api_credentials()

    # NEW-7: hook blocks .env and secrets/* while allowing .env.example
    assert check_staged_paths([".env", "secrets/db_password.txt", ".env.example"]) == [
        "blocked secret env file: .env",
        "blocked secret file: secrets/db_password.txt",
    ]

    # Legacy amulet URL without item_id still maps via curated map
    legacy = "/".join(["https:", "", "stalzone.com", "items", "icons", "amulet", "y5vw.png"])
    assert normalize_icon_url(legacy).endswith("/global/icons/artefact/biochemical/y5vw.png")
