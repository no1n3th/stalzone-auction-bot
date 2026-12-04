"""Golden regression suite for _robust_avg (>=30 cases, DB-19) and Round 2 regressions."""

from __future__ import annotations

import pytest

from database.repositories.history import _robust_avg

GOLDEN_CASES: list[tuple[list[float], list[int] | None, float | None]] = [
    ([], None, None),
    ([100.0], None, 100.0),
    ([100.0], [5], 100.0),
    ([100.0, 200.0], None, 150.0),
    ([100.0, 140.0], None, 120.0),
    ([100.0, 900.0], None, 100.0),
    ([10.0, 100.0], None, 100.0),
    ([100.0, 110.0, 120.0], None, 110.0),
    ([100.0, 120.0, 900.0], None, 110.0),
    ([5.0, 100.0, 120.0], None, 110.0),
    ([100.0, 100.0, 100.0], None, 100.0),
    ([100.0, 100.0, 100.0, 100.0], None, 100.0),
    ([100.0, 102.0, 98.0, 101.0], None, 100.25),
    ([100.0, 105.0, 98.0, 102.0, 50_000_000.0], None, 101.25),
    ([1.0, 100_000.0, 105_000.0, 98_000.0, 102_000.0], None, 101_250.0),
    ([100.0, 200.0, 105.0, 95.0], [3, 1, 1, 1], 100.0),
    ([100.0, 100.0, 100.0, 200.0], [1, 1, 1, 1], 100.0),
    ([100.0, 110.0, 120.0, 130.0, 140.0], None, 120.0),
    ([100.0, 110.0, 120.0, 130.0, 140.0], [1, 2, 3, 2, 1], 120.0),
    ([50.0, 50.0, 50.0, 50.0, 50.0, 50.0], [0, 0, 0, 0, 0, 0], 50.0),
    ([10.0, 20.0, 30.0, 40.0], None, 25.0),
    ([10.0, 20.0, 30.0, 40.0, 50.0], None, 30.0),
    ([1000.0, 1010.0, 1020.0, 1030.0, 5000.0], None, 1015.0),
    ([200.0, 1000.0, 1010.0, 1020.0, 1030.0], None, 1015.0),
    ([100.0, 100.0, 101.0, 101.0], None, 100.5),
    ([100.0, 100.0, 100.0, 100.0, 100.0], [10, 1, 1, 1, 1], 100.0),
    ([100.0, 120.0, 140.0, 160.0], [1, 1, 1, 1], 130.0),
    ([100.0, 120.0, 140.0, 160.0], [4, 1, 1, 1], 117.14285714285714),
    ([10.0, 10.0, 10.0, 10.0, 10.0], None, 10.0),
    ([100.0, 250.0, 100.0, 100.0], None, 100.0),
    ([25.0, 100.0, 100.0, 100.0], None, 100.0),
]


@pytest.mark.parametrize("prices,amounts,expected", GOLDEN_CASES)
def test_db19_robust_avg_golden(
    prices: list[float], amounts: list[int] | None, expected: float | None
) -> None:
    actual = _robust_avg(prices, amounts)
    if expected is None:
        assert actual is None
    else:
        assert actual == pytest.approx(expected)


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
