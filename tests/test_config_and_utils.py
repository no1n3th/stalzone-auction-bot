"""Config loaders, lot model, token bucket, circuit breaker."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from config.artifacts import ArtifactConfig, ArtifactRegistry, liquidity_multiplier
from config.seasons import SeasonRegistry
from models.lot import Lot, parse_ptn
from utils.circuit_breaker import CircuitBreaker, CircuitState
from utils.rate_limiter import TokenBucket

ROOT = Path(__file__).resolve().parent.parent


class TestArtifactsConfig:
    def test_real_config_loads(self):
        reg = ArtifactRegistry(ROOT / "config/artifacts.yaml")
        assert len(reg) == 104
        # 5-tier liquidity system: S(12)+A(24)+B(26) are liquid, C(18)+D(24) illiquid
        assert len(reg.liquid) == 62
        assert len(reg.illiquid) == 42
        # tier table wiring: weights strictly decrease S -> D, unknown -> D
        assert reg.weight_for("ljn2") == 5 and reg.tier_for("ljn2") == "S"  # Морозец
        assert reg.weight_for("jky6") == 4 and reg.tier_for("jky6") == "A"  # Изюм
        assert reg.weight_for("qo59") == 3 and reg.tier_for("qo59") == "B"  # Жвачка
        assert reg.weight_for("zy7y") == 2 and reg.tier_for("zy7y") == "C"  # Ежик
        assert reg.weight_for("y5vw") == 1 and reg.tier_for("y5vw") == "D"  # Скорлупа
        assert reg.weight_for("zzzz") == 1 and reg.tier_for("zzzz") == "D"  # fallback
        # NET profit thresholds per tier (already after the 5% auction fee):
        # S=5.0, A=10.0, B=18.0, C=30.0, D/E=50.0
        assert reg.base_threshold_pct("ljn2") == 5.0  # S
        assert reg.base_threshold_pct("jky6") == 10.0  # A
        assert reg.base_threshold_pct("qo59") == 18.0  # B
        assert reg.base_threshold_pct("zy7y") == 12.0  # C
        assert reg.base_threshold_pct("y5vw") == 50.0  # D
        assert reg.base_threshold_pct("zzzz") == 50.0  # unknown -> D fallback
        # effective threshold = tier base x liquidity matrix «Quality × Upgrade»
        assert reg.threshold_for("ljn2", 4, upgrade=0) == pytest.approx(5.5)  # 5 x 1.1
        assert reg.threshold_for("jky6", 3, upgrade=15) == pytest.approx(9.0)  # 10 x 0.9
        assert reg.threshold_for("jky6", 2, upgrade=5) == pytest.approx(13.5)  # 10 x 1.35
        assert reg.threshold_for("qo59", 0, upgrade=10) == pytest.approx(45.0)  # 18 x 2.5
        assert reg.threshold_for("zy7y", 3, upgrade=13) == pytest.approx(16.2)  # 30 x 1.35
        assert reg.threshold_for("zzzz", 4, upgrade=7) == pytest.approx(75.0)  # 50 x 1.5

    def test_liquidity_matrix(self):
        lm = liquidity_multiplier
        # Обычный (0) / Необычный (1): dead stock at +10..+15 -> x2.5
        for q in (0, 1):
            for u in range(10, 16):
                assert lm(q, u) == 2.5
            assert lm(q, 9) == 1.0 and lm(q, 0) == 1.0
        # Особый (2) / Редкий (3): golden middle x0.9 (+15), x1.35 (+5..+14)
        for q in (2, 3):
            assert lm(q, 15) == 0.9
            for u in range(5, 15):
                assert lm(q, u) == 1.35
            assert lm(q, 4) == 1.0 and lm(q, 0) == 1.0
        # Исключительный (4): x1.1 (+0/+15), x1.5 (+1..+14)
        assert lm(4, 0) == 1.1 and lm(4, 15) == 1.1
        for u in range(1, 15):
            assert lm(4, u) == 1.5
        # Легендарный (5): high ticket -> x1.4 to any level
        for u in (0, 7, 15):
            assert lm(5, u) == 1.4
        # neutral elsewhere + defensive coercion
        assert lm(9, 3) == 1.0
        assert lm("bad", "input") == 1.0

    def test_icon_category_field(self):
        art = ArtifactConfig(item_id="x", name="X", icon_category="biochemical")
        assert art.icon_category == "biochemical"
        with pytest.raises(Exception):
            ArtifactConfig(item_id="x", name="X", icon_category="amulets")


class TestParsePtn:
    """Strict additional.ptn parsing: never silently coerce junk to +0."""

    def test_stock_values(self):
        assert parse_ptn(None) == 0
        assert parse_ptn(0) == 0
        assert parse_ptn("0") == 0
        assert parse_ptn("") == 0

    def test_valid_range(self):
        assert parse_ptn(15) == 15
        assert parse_ptn("7") == 7
        assert parse_ptn(3.0) == 3  # float-ish spellings tolerated

    def test_invalid_markers(self):
        assert parse_ptn(16) is None
        assert parse_ptn(-1) is None
        assert parse_ptn("abc") is None
        assert parse_ptn(3.5) is None
        assert parse_ptn(True) is None  # bools are not sharpening levels

    def test_validation(self, tmp_path):
        bad = tmp_path / "bad.yaml"
        bad.write_text('artifacts:\n  - {item_id: "x", name: "X", min_quality: 99}\n')
        with pytest.raises(Exception):
            ArtifactRegistry(bad)

    def test_duplicate_rejected(self, tmp_path):
        dup = tmp_path / "dup.yaml"
        dup.write_text(
            "artifacts:\n" '  - {item_id: "x", name: "A"}\n' '  - {item_id: "x", name: "B"}\n'
        )
        with pytest.raises(ValueError, match="duplicate"):
            ArtifactRegistry(dup)

    def test_hot_reload(self, tmp_path):
        cfg = tmp_path / "a.yaml"
        cfg.write_text('artifacts:\n  - {item_id: "x", name: "A"}\n')
        reg = ArtifactRegistry(cfg)
        assert len(reg) == 1
        time.sleep(0.02)
        cfg.write_text('artifacts:\n  - {item_id: "x", name: "A"}\n  - {item_id: "y", name: "B"}\n')
        os.utime(cfg, (time.time() + 2, time.time() + 2))
        assert reg.maybe_reload()
        assert len(reg) == 2

    def test_missing_file(self, tmp_path):
        with pytest.raises(OSError):
            ArtifactRegistry(tmp_path / "nope.yaml")

    def test_upgrades_validation(self):
        with pytest.raises(Exception):
            ArtifactConfig(item_id="x", name="X", upgrades=(16,))


class TestSeasonsConfig:
    def test_real_config_loads(self):
        reg = SeasonRegistry(ROOT / "config/seasons.yaml")
        assert len(reg.all()) == 4
        from datetime import date

        winter_ids = reg.seasonal_item_ids(date(2026, 1, 15))
        assert "rn1z" in winter_ids  # Опал

    def test_missing_file_ok(self, tmp_path):
        reg = SeasonRegistry(tmp_path / "none.yaml")
        assert reg.all() == []


class TestLotModel:
    def test_from_api(self):
        lot = Lot.from_api(
            "y5vw",
            {
                "id": "123",
                "buyoutPrice": 5000,
                "amount": 2,
                "additional": {"qlt": 4, "ptn": 15},
                "endTime": "2027-01-01T00:00:00Z",
            },
        )
        assert lot.quality == 4 and lot.upgrade == 15
        assert lot.unit_price == 2500.0
        assert not lot.is_expired

    def test_expired(self):
        past = datetime.now(UTC) - timedelta(hours=1)
        lot = Lot(item_id="x", price=100, end_time=past)
        assert lot.is_expired

    def test_signature_unique(self):
        from datetime import UTC, datetime, timedelta

        t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        a = Lot(item_id="x", price=100, lot_id="1", start_time=t0, end_time=t0 + timedelta(hours=6))
        b = Lot(item_id="x", price=100, lot_id="2", start_time=t0, end_time=t0 + timedelta(hours=6))
        c = Lot(
            item_id="x",
            price=100,
            lot_id="2",
            start_time=t0 + timedelta(minutes=5),
            end_time=t0 + timedelta(hours=6, minutes=5),
        )
        assert a.signature == b.signature
        assert a.signature != c.signature

    def test_f26_lot_quality_range_validation(self):
        with pytest.raises(ValueError):
            Lot.from_api("y5vw", {"buyoutPrice": 100, "additional": {"qlt": 99}})
        with pytest.raises(ValueError):
            Lot.from_api("y5vw", {"buyoutPrice": 100, "additional": {"qlt": -1}})
        with pytest.raises(ValueError):
            Lot(item_id="y5vw", price=100, quality=6)


class TestTokenBucket:
    async def test_try_acquire(self):
        bucket = TokenBucket(capacity=2, refill_rate=1.0)
        assert await bucket.try_acquire()
        assert await bucket.try_acquire()
        assert not await bucket.try_acquire()

    async def test_acquire_waits(self):
        bucket = TokenBucket(capacity=1, refill_rate=100.0)
        await bucket.acquire()
        await bucket.acquire()  # returns quickly due to fast refill

    async def test_available(self):
        bucket = TokenBucket(capacity=5, refill_rate=1.0)
        assert bucket.available == pytest.approx(5.0)


class TestCircuitBreaker:
    async def test_open_after_failures(self):
        cb = CircuitBreaker("t", failure_threshold=2, window_sec=60, recovery_timeout=0.05)

        async def fail():
            raise RuntimeError("boom")

        for _ in range(2):
            with pytest.raises(RuntimeError):
                await cb.call(fail)
        assert cb.state == CircuitState.OPEN
        assert not cb.allow()

    async def test_half_open_recovers(self):
        cb = CircuitBreaker(
            "t", failure_threshold=1, window_sec=60, recovery_timeout=0.01, half_open_max_calls=1
        )

        async def fail():
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            await cb.call(fail)
        await __import__("asyncio").sleep(0.02)

        async def ok():
            return 1

        assert await cb.call(ok) == 1
        assert cb.state == CircuitState.CLOSED

    def test_sync_probes(self):
        cb = CircuitBreaker("t", failure_threshold=2)
        cb.on_failure()
        assert cb.allow()
        cb.on_failure()
        assert not cb.allow()
        cb.on_success()
        assert cb.state == CircuitState.CLOSED


def test_probe_neutral_outcomes_do_not_leak_half_open_permits() -> None:
    from utils.circuit_breaker import CircuitBreaker, CircuitState

    cb = CircuitBreaker(
        "t1-neutral", failure_threshold=1, recovery_timeout=0.0, half_open_max_calls=2
    )
    cb.on_failure()
    assert cb.state == CircuitState.OPEN
    for _ in range(5):
        try:
            with cb.probe():
                raise ValueError("404 permanent error")
        except ValueError:
            pass
    assert cb.state == CircuitState.HALF_OPEN
    assert cb.allow() is True


def test_probe_429_storm_in_half_open_does_not_lock_breaker() -> None:
    from utils.circuit_breaker import CircuitBreaker, CircuitState

    cb = CircuitBreaker("t1-429", failure_threshold=1, recovery_timeout=0.0, half_open_max_calls=2)
    cb.on_failure()
    for _ in range(5):
        with cb.probe() as pr:
            pr.verdict = None
    assert cb.state == CircuitState.HALF_OPEN
    with cb.probe() as pr:
        pr.verdict = "success"
    with cb.probe() as pr:
        pr.verdict = "success"
    assert cb.state == CircuitState.CLOSED


def test_secret_str_hides_secrets_and_masks_dsn_password() -> None:
    from config.settings import Settings
    from utils.logging_config import _collect_secrets, mask_text

    s = Settings(
        _env_file=None,
        client_id="public_client_123",
        client_secret="super_secret_value_99",
        telegram_bot_token="123456:ABCdefSecretToken",
        telegram_subscribe_secret="sub_secret_phrase",
        discord_webhook_url="https://discord.com",
        database_url="postgresql+asyncpg://stalzone:DbPassWord123@db:5432/stalzone",
    )
    assert "super_secret_value_99" not in repr(s)
    assert "123456:ABCdefSecretToken" not in str(s.model_dump())
    secrets = _collect_secrets(s)
    assert "public_client_123" not in secrets
    assert "DbPassWord123" in secrets
    masked = mask_text("connect failed with DbPassWord123 and super_secret_value_99", secrets)
    assert "DbPassWord123" not in masked
    assert "super_secret_value_99" not in masked


def test_metrics_collector_lazily_registers_dynamic_counters() -> None:
    from metrics.metrics import MetricsCollector

    m = MetricsCollector(enabled=True)
    m.inc("worker_crash_x")
    assert b"stalzone_worker_crash_x" in m.render()


async def test_container_start_applies_timezone_to_footer(tmp_path) -> None:
    from datetime import UTC, datetime

    from config.settings import Settings
    from utils.container import AppContainer
    from utils.notify_card import footer_text, set_default_timezone

    s = Settings(
        _env_file=None,
        client_id="cid",
        client_secret="csec",
        timezone="UTC",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 't13.db'}",
    )
    c = AppContainer(s)
    await c.start(with_workers=False)
    try:
        ft = footer_text(10, when=datetime(2026, 12, 1, 15, 0, tzinfo=UTC))
        assert "15:00" in ft
    finally:
        await c.stop()
        set_default_timezone("Europe/Moscow")


async def test_f50_rate_limiter_refill_rate_cap() -> None:
    tb = TokenBucket(capacity=400, refill_rate=5.0)
    for _ in range(20):
        await tb.update_from_headers({"x-ratelimit-remaining": "400"})
    assert tb.refill_rate <= 10.0
