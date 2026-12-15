"""SEC-01..SEC-04 regression tests: token/webhook patterns, final-string masking, live registry."""

from __future__ import annotations

import io
import logging
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog

from config.settings import Settings
from utils import logging_config
from utils.logging_config import (
    MaskingFormatter,
    _collect_secrets,
    configure_logging,
    mask_sensitive,
    mask_text,
    mask_url_credentials,
    read_last_shutdown_info,
    refresh_secrets,
)

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
WEBHOOK = "https://discord.com/api/webhooks/123456789/abcdef_token1234567890"
BOT_URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"


@pytest.fixture(autouse=True)
def _restore_secret_registry() -> Iterator[None]:
    saved = list(logging_config._SECRET_REGISTRY)
    yield
    logging_config._SECRET_REGISTRY[:] = saved


def _settings(**kwargs: object) -> Settings:
    return Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:", **kwargs)


def _record_with_exc() -> logging.LogRecord:
    try:
        raise ValueError(f"upstream {WEBHOOK} auth {TOKEN}")
    except ValueError:
        exc_info = sys.exc_info()
    return logging.LogRecord(
        "sec01", logging.ERROR, __file__, 1, "request failed %s", (TOKEN,), exc_info
    )


def test_sec01_bare_token_and_bot_url_masked() -> None:
    refresh_secrets(_settings())
    masked = mask_text(f"call {BOT_URL} with {TOKEN}")
    assert TOKEN not in masked
    assert "bot123456789" not in masked
    assert masked == "call https://api.telegram.org/***/sendMessage with ***"


def test_sec02_exc_info_masked_single_handler() -> None:
    handler = logging.StreamHandler(io.StringIO())
    handler.setFormatter(MaskingFormatter("%(message)s"))
    out = handler.format(_record_with_exc())
    assert TOKEN not in out
    assert WEBHOOK not in out
    assert "***" in out
    assert "ValueError" in out

    class _Leaky:
        def __str__(self) -> str:
            return f"webhook={WEBHOOK}"

    rec = logging.LogRecord("sec01", logging.ERROR, __file__, 1, "obj %s", (_Leaky(),), None)
    out = handler.format(rec)
    assert WEBHOOK not in out
    assert "***" in out


def test_sec02_exc_info_masked_two_handler_ordering() -> None:
    configure_logging(_settings(), level="INFO")
    handlers = logging.getLogger().handlers
    assert handlers
    assert all(isinstance(h.formatter, MaskingFormatter) for h in handlers)
    for order in (handlers, list(reversed(handlers))):
        rec = _record_with_exc()
        for h in order:
            assert h.filter(rec)
            out = h.format(rec)
            assert TOKEN not in out
            assert WEBHOOK not in out
            assert "***" in out


def test_sec02_stack_info_masked() -> None:
    rec = logging.LogRecord("sec01", logging.ERROR, __file__, 1, "boom", None, None)
    rec.stack_info = f'Stack (most recent call last):\n  File "x.py", line 1\n    send({TOKEN!r})\n'
    handler = logging.StreamHandler(io.StringIO())
    handler.setFormatter(MaskingFormatter("%(message)s"))
    out = handler.format(rec)
    assert TOKEN not in out
    assert "***" in out


def test_sec03_mask_text_without_list_uses_registry() -> None:
    refresh_secrets(_settings(client_secret="registry_secret_42"))
    masked = mask_text("leak registry_secret_42 here")
    assert "registry_secret_42" not in masked
    assert "***" in masked
    merged = mask_text("registry_secret_42 plus extra_secret_99", ["extra_secret_99"])
    assert "registry_secret_42" not in merged
    assert "extra_secret_99" not in merged
    assert mask_sensitive({"note": "registry_secret_42"})["note"] == "***"


def test_sec03_rotation_masks_through_same_bound_logger(capsys: pytest.CaptureFixture[str]) -> None:
    old_secret = "old_rotation_secret_a1"
    new_secret = "new_rotation_secret_b2"
    configure_logging(_settings(client_secret=old_secret), level="INFO")
    bound = structlog.get_logger("sec01_rotation")
    bound.info("warmup", secret=old_secret)
    configure_logging(_settings(client_secret=new_secret), level="INFO")
    bound.info("rotated_event", secret=new_secret)
    logging.getLogger("sec01_plain").info("plain %s", new_secret)
    out = capsys.readouterr().out
    assert old_secret not in out
    assert new_secret not in out
    assert "rotated_event" in out
    assert "plain ***" in out


def test_sec03_min_substring_length_stays_six() -> None:
    s = _settings(client_secret="five5", telegram_subscribe_secret="six666")
    secrets = _collect_secrets(s)
    assert "five5" not in secrets
    assert "six666" in secrets
    refresh_secrets(s)
    masked = mask_text("aa five5 bb six666 cc")
    assert "five5" in masked
    assert "six666" not in masked
    assert "***" in masked


def test_sec04_discord_versioned_and_uppercase_masked() -> None:
    urls = [
        "https://discord.com/api/v10/webhooks/123456789/abcdef_token1234567890",
        "https://canary.discord.com/api/v9/webhooks/123456789/abcdef_token1234567890",
        "https://ptb.discordapp.com/api/v10/webhooks/123456789/abcdef_token1234567890",
        "HTTPS://DISCORD.COM/API/WEBHOOKS/123456789/abcdef_token1234567890",
        "https://CANARY.DISCORDAPP.COM/api/v9/webhooks/123456789/abcdef_token1234567890",
    ]
    for url in urls:
        masked = mask_text(f"post {url} failed")
        assert url not in masked
        assert "abcdef_token1234567890" not in masked
        assert "***" in masked


def test_sec04_empty_user_proxy_masked() -> None:
    assert mask_url_credentials("socks5://:pass@h:1080") == "socks5://:***@h:1080"
    masked = mask_text("connect socks5://:pass@h:1080 refused")
    assert "pass" not in masked
    assert "socks5://:***@h:1080" in masked


def test_sec04_masking_is_idempotent() -> None:
    refresh_secrets(_settings(client_secret="idem_secret_77"))
    text = f"{BOT_URL} {WEBHOOK} socks5://user:pw123456@h:1080 idem_secret_77"
    once = mask_text(text)
    assert "idem_secret_77" not in once
    assert "pw123456" not in once
    assert mask_text(once) == once


def test_read_last_shutdown_info_display_tz(tmp_path: Path) -> None:
    log_file = tmp_path / "bot.log"
    log_file.write_text(
        '{"timestamp": "2026-12-01T10:00:00Z", "event": "bot_stopped"}\n', encoding="utf-8"
    )
    default = read_last_shutdown_info(log_file)
    assert set(default) == {"started_at", "last_seen", "downtime", "reason"}
    assert default["last_seen"] == "01.12.2026 13:00:00 МСК"
    assert default["started_at"].endswith("МСК")
    assert default["reason"] == "Плановая остановка"
    utc = read_last_shutdown_info(log_file, display_tz="UTC")
    assert set(utc) == set(default)
    assert utc["last_seen"] == "01.12.2026 10:00:00 UTC"
    assert utc["reason"] == default["reason"]
    assert utc["downtime"] == default["downtime"]
