"""SEC-01..SEC-04: bot-URL token masking, traceback/stack_info redaction,
live secret registry (rotation) and extended URL/webhook patterns."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

import utils.logging_config as lc
from config.settings import Settings

TG_ID = "1234567890"
TG_SECRET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"  # 35 chars
FAKE_TOKEN = f"{TG_ID}:{TG_SECRET}"
FAKE_BOT_URL = f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage"
FAKE_WEBHOOK = "https://discord.com/api/v10/webhooks/123456789/abcdef_token1234567890"


class _CapturingHandler(logging.Handler):
    """Plain handler: deliberately unprotected unless the test protects it."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@pytest.fixture
def capture() -> Any:
    """Replace root handlers with one/two capturing handlers, restore afterwards."""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level

    def _install(count: int = 1) -> list[_CapturingHandler]:
        caps = [_CapturingHandler() for _ in range(count)]
        root.handlers[:] = caps
        root.setLevel(logging.DEBUG)
        return caps

    yield _install

    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


def _settings(**kwargs: Any) -> Settings:
    return Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:", **kwargs)


def _raise_and_log(logger: logging.Logger, **kw: Any) -> None:
    try:
        raise ValueError(f"boom {FAKE_WEBHOOK} {FAKE_TOKEN}")
    except ValueError:
        logger.error("send failed", exc_info=True, **kw)


# --- SEC-01: bare token AND bot-URL token -----------------------------------


def test_mask_text_bare_token_and_bot_url() -> None:
    assert FAKE_TOKEN not in lc.mask_text(f"err {FAKE_TOKEN} here")
    masked = lc.mask_text(FAKE_BOT_URL)
    assert TG_SECRET not in masked
    assert TG_ID not in masked
    assert "***" in masked
    assert masked.endswith("/sendMessage")
    # idempotent
    assert lc.mask_text(masked) == masked


def test_exported_patterns_are_public_compiled_regexes() -> None:
    for name in ("URL_CREDENTIALS_RE", "TG_TOKEN_RE", "DISCORD_WEBHOOK_RE"):
        pattern = getattr(lc, name)
        assert hasattr(pattern, "sub"), name
        # legacy private aliases still resolve to the same objects
        assert getattr(lc, f"_{name}") is pattern


# --- SEC-02: tracebacks / stack info reach the handler unmasked --------------


def test_exc_info_masked_with_single_handler(capture: Any) -> None:
    lc.configure_logging(_settings(telegram_bot_token=FAKE_TOKEN), level="INFO")
    (cap,) = capture(1)
    lc.protect_handler(cap)
    _raise_and_log(logging.getLogger("sec02.single"))
    out = "\n".join(cap.lines)
    assert cap.lines, "handler produced no output"
    assert FAKE_TOKEN not in out
    assert "abcdef_token" not in out
    assert "Traceback (most recent call last)" in out


def test_exc_info_masked_with_two_handlers(capture: Any) -> None:
    """The first handler renders/caches exc_text; the second must stay clean too."""
    lc.configure_logging(_settings(telegram_bot_token=FAKE_TOKEN), level="INFO")
    first, second = capture(2)
    lc.protect_handler(first)
    lc.protect_handler(second)
    _raise_and_log(logging.getLogger("sec02.two"))
    assert len(first.lines) == len(second.lines) == 1
    assert FAKE_TOKEN not in first.lines[0] + second.lines[0]
    assert "abcdef_token" not in first.lines[0] + second.lines[0]


def test_stack_info_is_masked(capture: Any) -> None:
    lc.configure_logging(_settings(telegram_bot_token=FAKE_TOKEN), level="INFO")
    (cap,) = capture(1)
    lc.protect_handler(cap)
    _raise_and_log(logging.getLogger("sec02.stack"), stack_info=True)
    out = "\n".join(cap.lines)
    assert "Stack (most recent call last)" in out
    assert FAKE_TOKEN not in out


def test_non_string_args_are_masked_after_stringification(capture: Any) -> None:
    class Leaky:
        """Only stringified while the record is rendered — invisible to a filter."""

        def __str__(self) -> str:
            return f"proxy socks5://u:SecretProxy99@h:1080 raw {FAKE_TOKEN}"

    lc.configure_logging(_settings(telegram_bot_token=FAKE_TOKEN), level="INFO")
    (cap,) = capture(1)
    lc.protect_handler(cap)
    logging.getLogger("sec02.args").error("failed %s", Leaky())
    out = "\n".join(cap.lines)
    assert FAKE_TOKEN not in out
    assert "SecretProxy99" not in out
    assert "failed proxy socks5://u:***@h:1080 raw ***" in out


def test_dict_style_args_are_masked(capture: Any) -> None:
    lc.configure_logging(_settings(telegram_bot_token=FAKE_TOKEN), level="INFO")
    (cap,) = capture(1)
    lc.protect_handler(cap)
    logging.getLogger("sec02.kwargs").error("failed %(detail)s", {"detail": f"tok {FAKE_TOKEN}"})
    out = "\n".join(cap.lines)
    assert FAKE_TOKEN not in out


# --- SEC-03: live registry, mask_text without a list, rotation --------------


def test_mask_text_without_list_uses_registry() -> None:
    lc.refresh_secrets(_settings(client_secret="registrywidevalue"))
    assert "registrywidevalue" in lc.get_secrets()
    masked = lc.mask_text("leak registrywidevalue here")  # NO explicit list
    assert "registrywidevalue" not in masked
    # an explicit list is MERGED with the registry, not a replacement
    merged = lc.mask_text("Aaaa1111 and registrywidevalue", ["Aaaa1111"])
    assert "Aaaa1111" not in merged and "registrywidevalue" not in merged


def test_rotation_masks_new_secret_through_bound_logger_and_plain_logging(
    capture: Any,
) -> None:
    secret_a = "oldsecretvalueAA"
    secret_b = "newsecretvalueBB"
    lc.configure_logging(_settings(client_secret=secret_a), level="INFO")
    bound = lc.structlog.get_logger("sec03.rotated").bind(component="rotation")
    (cap,) = capture(1)
    lc.protect_handler(cap)
    logging.getLogger().handlers[0].setLevel(logging.DEBUG)

    # rotate A -> B without reconfiguring logging at all
    lc.refresh_secrets(_settings(client_secret=secret_b))
    assert secret_a not in lc.get_secrets() and secret_b in lc.get_secrets()

    bound.warning(f"token now {secret_b}")
    logging.getLogger("plain").error(f"also {secret_b}")
    out = "\n".join(cap.lines)
    assert out, "no log lines captured"
    assert secret_b not in out
    # the already-bound structlog logger still emits JSON through the pipeline
    assert json.loads(out.splitlines()[0])["component"] == "rotation"


def test_configure_logging_refreshes_registry_in_place() -> None:
    registry_before = lc.get_secrets()
    lc.configure_logging(_settings(client_secret="freshconfiguredvalue"))
    assert "freshconfiguredvalue" in registry_before
    assert lc.get_secrets() is registry_before


# --- min length stays 6 -----------------------------------------------------


def test_short_values_are_not_substring_masked_but_six_chars_are() -> None:
    # mask_text itself is length-agnostic (callers may pass anything); the 6-char
    # floor lives in _collect_secrets, which feeds the live registry.
    five = "abcde"
    six = "abcdef"
    assert lc.mask_text("five abcde", [five]) == "five ***"

    registry = lc.get_secrets()
    backup = list(registry)
    try:
        registry.clear()
        lc.refresh_secrets(_settings(client_secret=five))
        assert five not in lc.get_secrets()
        assert lc.mask_text(f"leak {five}") == f"leak {five}"  # NOT masked: too short
        lc.refresh_secrets(_settings(client_secret=six))
        assert six in lc.get_secrets()
        assert six not in lc.mask_text(f"leak {six}")  # masked at exactly 6 chars
        assert lc.MIN_SECRET_LENGTH == 6
    finally:
        registry.clear()
        registry.extend(backup)


# --- SEC-04: versioned/uppercase Discord, empty URL username ----------------


def test_discord_versioned_and_uppercase_urls_masked() -> None:
    for url in (
        FAKE_WEBHOOK,
        "https://discord.com/api/webhooks/123456789/abcdef_token1234567890",
        "https://canary.discordapp.com/api/v9/webhooks/42/secret-token-value",
        "https://DISCORD.COM/api/v10/webhooks/42/SECRETtoken",
        "https://PTB.DiscordApp.COM/api/webhooks/7/x-y_z",
    ):
        masked = lc.mask_text(f"post to {url} failed")
        assert "webhooks" not in masked.lower(), url
        assert "***" in masked


def test_url_credentials_with_empty_username_masked() -> None:
    masked = lc.mask_text("proxy socks5://:passw@host:1080 rotated")
    assert "passw@" not in masked
    assert masked == "proxy socks5://:***@host:1080 rotated"
    assert lc.mask_text("http://user:pw@h/") == "http://user:***@h/"


# --- read_last_shutdown_info timezone argument ------------------------------


def test_read_last_shutdown_info_default_and_optional_tz(tmp_path: Path) -> None:
    log_file = tmp_path / "bot.log"
    log_file.write_text(
        '{"timestamp": "2026-12-01T10:00:00Z", "event": "bot_stopped"}\n', encoding="utf-8"
    )
    default = lc.read_last_shutdown_info(log_file)
    utc = lc.read_last_shutdown_info(log_file, tz_name="UTC")
    assert set(default) == set(utc) == {"started_at", "last_seen", "downtime", "reason"}
    assert default["reason"] == "Плановая остановка" == utc["reason"]
    assert default["last_seen"].endswith("МСК")
    assert utc["last_seen"].endswith("(UTC)")
    assert default["last_seen"] != utc["last_seen"]
