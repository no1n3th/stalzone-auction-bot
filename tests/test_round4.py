"""Phase 0..5 regression tests for Round 4 (F-01..F-25)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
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


async def test_f04_f07_f08_f09_phase1_part1(tmp_path: Path) -> None:
    import json
    from datetime import UTC, datetime, timedelta

    from api.client import StalzoneClient
    from config.artifacts import ArtifactRegistry
    from config.settings import Settings
    from database.engine import Database
    from database.repositories.misc import DLQRepository, MetaStateRepository
    from scanner.workers import _hot_register_new_items

    # F-04: dump_dynamic / load_dynamic persistence across restart
    art_yaml = tmp_path / "artifacts.yaml"
    dyn_json = tmp_path / "dynamic_artifacts.json"
    art_yaml.write_text(
        'artifacts:\n  - {item_id: "y5vw", name: "Скорлупа", tier: "D"}\n', encoding="utf-8"
    )
    items_json = tmp_path / "items_db.json"
    items_json.write_text(
        json.dumps({"dyn_art": {"name": "Динамический", "category": "artefact/thermal"}}),
        encoding="utf-8",
    )
    reg = ArtifactRegistry(art_yaml)
    s = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        items_db_path=str(items_json),
        dynamic_artifacts_path=str(dyn_json),
    )
    c = SimpleNamespace(
        settings=s,
        artifacts=reg,
        item_names={"dyn_art": "Динамический"},
        scheduler=None,
        scanner=None,
    )
    _hot_register_new_items(c, ["dyn_art"])
    assert dyn_json.is_file()

    reg_restarted = ArtifactRegistry(art_yaml)
    assert reg_restarted.get("dyn_art") is None
    assert reg_restarted.load_dynamic(dyn_json) == 1
    assert reg_restarted.get("dyn_art") is not None

    # F-07: (a) 304 ignored when cached_db is empty; (b) deleted tree item pruned from cache
    dest = tmp_path / "sync_items.json"
    sha_f = tmp_path / "sync_sha.json"
    etag_f = sha_f.with_suffix(".etag")
    etag_f.write_text('"stale-etag"', encoding="utf-8")

    class FakeResp:
        def __init__(self, status: int, body=None, headers=None):
            self.status = status
            self._body = body
            self.headers = headers or {}

        def raise_for_status(self):
            if self.status >= 400:
                raise RuntimeError(f"http {self.status}")

        async def json(self, **_kw):
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    seen_headers: list[dict] = []

    class FakeSess:
        def __init__(self, resps):
            self._resps = list(resps)

        def get(self, url, headers=None, **_kw):
            seen_headers.append(dict(headers or {}))
            if url.endswith(".zip"):
                return FakeResp(404)
            return self._resps.pop(0)

    tree_1 = {
        "truncated": False,
        "tree": [
            {"type": "blob", "path": "ru/items/artefact/thermal/a1.json", "sha": "s1"},
            {"type": "blob", "path": "ru/items/artefact/thermal/a2.json", "sha": "s2"},
        ],
    }
    sess1 = FakeSess(
        [
            FakeResp(200, tree_1, {"ETag": '"e2"'}),
            FakeResp(200, {"name": {"lines": {"ru": "A1"}}}),
            FakeResp(200, {"name": {"lines": {"ru": "A2"}}}),
        ]
    )
    cli1 = StalzoneClient(s, sess1)  # type: ignore[arg-type]
    cnt1, new1 = await cli1.sync_items_db(dest, sha_cache_path=sha_f)
    assert "If-None-Match" not in seen_headers[0]
    assert cnt1 == 2 and sorted(new1) == ["a1", "a2"]

    # Now a2 is removed from GitHub tree -> pruned from cached_db
    tree_2 = {
        "truncated": False,
        "tree": [{"type": "blob", "path": "ru/items/artefact/thermal/a1.json", "sha": "s1"}],
    }
    sess2 = FakeSess([FakeResp(200, tree_2, {"ETag": '"e3"'})])
    cli2 = StalzoneClient(s, sess2)  # type: ignore[arg-type]
    cnt2, _ = await cli2.sync_items_db(dest, sha_cache_path=sha_f)
    assert cnt2 == 1
    assert set(json.loads(dest.read_text(encoding="utf-8"))) == {"a1"}

    # F-08: orphan DLQ pending & old notify:* meta_state pruning
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'f08.db').as_posix()}", run_migrations=True)
    await db.connect()
    try:
        from sqlalchemy import update

        from database.orm import DLQRow, MetaStateRow

        async with db.session(write=True) as ses:
            dlq = DLQRepository(ses)
            r_tg = await dlq.add("telegram", {"x": 1})
            r_dc = await dlq.add("discord", {"x": 2})
            old_ts = datetime.now(UTC) - timedelta(days=10)
            await ses.execute(
                update(DLQRow).where(DLQRow.id.in_([r_tg.id, r_dc.id])).values(created_at=old_ts)
            )
            pruned_orphan = await dlq.prune_orphan_pending(["discord"], older_than_days=7)
            assert pruned_orphan == 1
            assert await dlq.count_pending() == 1
            assert await dlq.count_dead() == 1

            ms = MetaStateRepository(ses)
            await ms.set("notify:dump:y5vw:4:0", "old")
            await ms.set("invalid:y5vw:4:0", "keep")
            await ses.execute(update(MetaStateRow).values(updated_at=old_ts))
            assert await ms.prune_prefix_older_than("notify:", older_than_minutes=360) == 1
            assert await ms.get("invalid:y5vw:4:0") == "keep"
    finally:
        await db.close()


async def test_f10_f14_f19_f24_phase1_part2() -> None:

    from api.client import StalzoneClient
    from config.settings import Settings
    from scanner.filters import competitor_gate
    from utils.rate_limiter import TokenBucket

    # F-10: unified competitor_gate
    assert competitor_gate(4.0) == 3.0
    assert competitor_gate(20.0) == 10.0

    # F-14: first rate-limit hint is fresh
    tb = TokenBucket(capacity=400, refill_rate=6.0)
    await tb.update_from_headers({"x-ratelimit-remaining": "50"})
    assert tb.available <= 50.5

    # F-19: get_history paginates across 200-row pages
    s = Settings(_env_file=None, client_id="c", client_secret="s")
    p1 = [{"price": i} for i in range(200)]
    p2 = [{"price": 200 + i} for i in range(150)]
    calls: list[dict] = []

    class FakeResp:
        def __init__(self, data):
            self.status = 200
            self.headers = {}
            self._data = data

        def raise_for_status(self):
            pass

        async def json(self):
            return self._data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeSess:
        def get(self, url, params=None, **_kw):
            calls.append(dict(params or {}))
            return FakeResp({"prices": p1 if len(calls) == 1 else p2})

    cli = StalzoneClient(s, FakeSess())  # type: ignore[arg-type]
    res = await cli.get_history("y5vw", limit=500)
    assert len(res) == 350 and len(calls) == 2 and calls[1]["offset"] == 200


async def test_f12_f13_f17_f22_f23_phase2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import logging
    from unittest.mock import AsyncMock, patch

    from config.settings import Settings
    from metrics.metrics import MetricsCollector
    from notify.discord import DiscordNotifier
    from notify.telegram_bot import TelegramNotifier
    from scanner.workers import oom_monitor_worker
    from utils.chart import aggregate_price_buckets, render_price_chart
    from utils.logging_config import configure_logging

    s = Settings(
        _env_file=None,
        notify_proxy_urls="socks5://user:SecretProxy99@127.0.0.1:1081",
        telegram_bot_token="tok",
        telegram_chat_ids="42",
        discord_webhook_url="https://discord.com",
        notify_send_interval_sec=0,
    )
    configure_logging(s, level="INFO")
    rec = logging.LogRecord(
        "aiohttp",
        logging.ERROR,
        "",
        1,
        "fail %s",
        ("socks5://user:SecretProxy99@127.0.0.1:1081",),
        None,
    )
    for h in logging.getLogger().handlers:
        h.filter(rec)
    assert "SecretProxy99" not in rec.getMessage()

    sleeps: list[float] = []
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=sleeps.append))
    tn = TelegramNotifier(s, bot=SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock()))
    await tn._send_one({"renderable": "m1", "chart_png": None})
    await tn._send_one({"renderable": "m2", "chart_png": None})
    assert any(d >= 0.9 for d in sleeps)

    s_rot = s.model_copy(
        update={"discord_proxy_urls": "socks5://127.0.0.1:1081,socks5://127.0.0.1:1082"}
    )
    calls = 0

    def fail_post(*_a, **_kw):
        nonlocal calls
        calls += 1
        raise OSError("drop")

    dn = DiscordNotifier(s_rot, session=SimpleNamespace(post=fail_post))
    if dn._proxy_session is not None:
        await dn._proxy_session.close()
        dn._proxy_session = None
    dn._rebuild_proxy_session = lambda: None  # type: ignore[method-assign]
    assert await dn._send_one({"embed": {"title": "T"}}) is False
    assert calls == 2

    pts = [(f"2026-11-{d:02d} 10:00:00", 100.0 + d, 2) for d in range(1, 6)]
    buckets = aggregate_price_buckets(pts)
    assert render_price_chart("T", pts, current_price=95.0, pre_buckets=buckets)[:4] == b"\x89PNG"  # type: ignore[index]

    stop = asyncio.Event()
    m = MetricsCollector(enabled=True)
    m.observe("scan_duration_seconds", 0.12)
    assert b"stalzone_scan_duration_seconds" in m.render()
    c_oom = SimpleNamespace(
        settings=s.model_copy(update={"oom_watchdog_mb": 100, "oom_check_interval_sec": 0.01}),
        metrics=m,
    )
    with (
        patch("scanner.workers.cgroup_memory_limit_bytes", return_value=100 * 1024 * 1024),
        patch("scanner.workers.cgroup_memory_usage_bytes", return_value=50 * 1024 * 1024),
        pytest.raises(SystemExit) as oom_exc,
    ):
        await asyncio.wait_for(oom_monitor_worker(c_oom, stop), timeout=2.0)
    assert oom_exc.value.code == 75
    assert stop.is_set()


def test_f15_f16_icons_single_source_and_settings_json_validation() -> None:
    import pytest
    from pydantic import ValidationError

    from config.icons import icon_category_for_id, normalize_icon_url
    from config.settings import Settings
    from scanner import engine as eng_mod
    from utils import notify_card as nc_mod

    assert eng_mod.icon_category_for_id is icon_category_for_id
    assert nc_mod.normalize_icon_url is normalize_icon_url
    assert icon_category_for_id("y5vw") == "biochemical"

    with pytest.raises(ValidationError, match="liquid_earnings_by_quality_json"):
        Settings(_env_file=None, liquid_earnings_by_quality_json="{broken")
    with pytest.raises(ValidationError, match="discord_extra_webhooks_json"):
        Settings(_env_file=None, discord_extra_webhooks_json='{"not": "list"}')

    s_ok = Settings(_env_file=None)
    assert s_ok.api_group["region"] == "RU"
    assert s_ok.scanner_group["min_sample_size"] == 10
    assert s_ok.notifications_group["chart_enabled"] is True
    assert "database_url" in s_ok.db_group


def test_f21_hypothesis_invariants_on_pricing_and_profit_filter() -> None:
    from hypothesis import given, settings
    from hypothesis import strategies as st

    from config.artifacts import ArtifactConfig
    from models.lot import Lot
    from scanner.filters import ProfitFilter, ScanContext
    from scanner.pricing import profit_pct, profit_with_fee

    @given(
        buyout=st.integers(min_value=1, max_value=500_000_000),
        ref=st.floats(
            min_value=1.0, max_value=500_000_000.0, allow_nan=False, allow_infinity=False
        ),
        fee=st.floats(min_value=0.0, max_value=50.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=80)
    def _prop_profit(buyout: int, ref: float, fee: float) -> None:
        np_val = profit_with_fee(ref, buyout, fee / 100.0)
        pct_val = profit_pct(ref, buyout, fee / 100.0)
        if np_val < 0:
            assert pct_val < 0
        elif np_val > 0:
            assert pct_val > 0

    _prop_profit()

    # Sharpened lot without own stats MUST NEVER pass ProfitFilter even with huge stock avg
    pf = ProfitFilter()
    art = ArtifactConfig(item_id="y5vw", name="S", tier="D")
    lot = Lot(item_id="y5vw", lot_id="1", price=100, quality=4, upgrade=5)
    ctx = ScanContext(
        artifact=art,
        fee=0.05,
        fee_pct=5.0,
        earnings_by_quality={4: 18.0},
        avg_cache={(4, 0): 10_000_000.0},
        samples={(4, 0): 100, (4, 5): 0},
        min_sample_size=10,
    )
    assert pf.check(lot, ctx) is False
