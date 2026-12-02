"""Config loaders, lot model, token bucket, circuit breaker."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from config.artifacts import ArtifactConfig, ArtifactRegistry
from config.seasons import SeasonRegistry
from models.lot import Lot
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
        # base thresholds per tier (+0/+15 -> x1.0, +1..+14 -> x1.6)
        assert reg.threshold_for("ljn2", 0, 1000.0, upgrade=0) == 8.0
        assert reg.threshold_for("jky6", 0, 1000.0, upgrade=15) == 12.0
        assert reg.threshold_for("jky6", 0, 1000.0, upgrade=5) == pytest.approx(19.2)
        assert reg.threshold_for("qo59", 0, 1000.0, upgrade=10) == pytest.approx(32.0)
        assert reg.threshold_for("zy7y", 0, 1000.0, upgrade=13) == pytest.approx(56.0)
        assert reg.threshold_for("zzzz", 0, 1000.0, upgrade=7) == pytest.approx(96.0)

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
        a = Lot(item_id="x", price=100, lot_id="1")
        b = Lot(item_id="x", price=100, lot_id="2")
        assert a.signature != b.signature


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
