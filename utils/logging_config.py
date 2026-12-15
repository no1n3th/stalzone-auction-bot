"""structlog configuration: JSON renderer, correlation id, secret masking."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from structlog.contextvars import merge_contextvars

MASK = "***"
_SENSITIVE_KEYS = {"password", "token", "secret", "authorization", "api_key", "apikey"}

# scheme://[user]:password@host[:port] -> mask the password part of proxy URLs.
URL_CREDENTIALS_RE = re.compile(
    r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://)(?P<user>[^:/@\s]*):(?P<password>[^@\s]+)@"
)
# The optional literal ``bot`` prefix covers .../bot<ID>:<secret>/sendMessage URLs:
# the preceding ``t`` is a word char, so a plain \b boundary would never match there.
TG_TOKEN_RE = re.compile(r"(?<!\w)(?:bot)?\d{8,10}:[A-Za-z0-9_-]{35}")
DISCORD_WEBHOOK_RE = re.compile(
    r"https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/[\w-]+",
    re.IGNORECASE,
)

# Live registry: mutated in place by refresh_secrets so already-bound loggers and
# cached structlog processor chains pick up rotated secrets without re-binding.
_SECRET_REGISTRY: list[str] = []


def refresh_secrets(settings: Any) -> list[str]:
    """Recompute configured secrets and update the live registry IN PLACE."""
    secrets = _collect_secrets(settings)
    _SECRET_REGISTRY[:] = secrets
    return secrets


def mask_url_credentials(text: str) -> str:
    """Redact passwords inside URLs like ``socks5://user:pass@host:1080``.

    Returns ``socks5://user:***@host:1080`` so proxy strategies can be logged
    (rotation events, connection errors) without leaking credentials.
    """
    return URL_CREDENTIALS_RE.sub(lambda m: f"{m.group('scheme')}{m.group('user')}:{MASK}@", text)


def mask_sensitive(value: Any, secrets: list[str] | None = None) -> Any:
    """Recursively redact values under sensitive-looking dict keys and string secrets."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, val in value.items():
            if isinstance(key, str) and any(s in key.lower() for s in _SENSITIVE_KEYS):
                out[key] = MASK
            else:
                out[key] = mask_sensitive(val, secrets)
        return out
    if isinstance(value, list):
        return [mask_sensitive(v, secrets) for v in value]
    if isinstance(value, str):
        return mask_text(value, secrets)
    return value


def mask_text(text: str, secrets: list[str] | None = None) -> str:
    """Replace every known secret value or token/webhook URL occurring in ``text``.

    Without an explicit list the live registry is used; an explicit list is merged
    with it. Never raises.
    """
    try:
        masked = mask_url_credentials(text)
        masked = TG_TOKEN_RE.sub(MASK, masked)
        masked = DISCORD_WEBHOOK_RE.sub(MASK, masked)
        combined = _SECRET_REGISTRY if secrets is None else [*_SECRET_REGISTRY, *secrets]
        for secret in combined:
            if secret and secret in masked:
                masked = masked.replace(secret, MASK)
        return masked
    except Exception:
        return text


def _collect_secrets(settings: Any) -> list[str]:
    from pydantic import SecretStr
    from sqlalchemy.engine import make_url

    def _val(x: Any) -> Any:
        return x.get_secret_value() if isinstance(x, SecretStr) else x

    candidates: list[Any] = []
    for attr in (
        "client_secret",
        "discord_webhook_url",
        "telegram_bot_token",
        "telegram_subscribe_secret",
        "database_url",
    ):
        candidates.append(_val(getattr(settings, attr, None)))
    for w in getattr(settings, "discord_webhooks", []) or []:
        candidates.append(_val(w))
    proxy_urls: list[str] = []
    for attr in (
        "notify_proxy_urls",
        "discord_proxy_urls",
        "telegram_proxy_urls",
        "notify_proxy_url",
        "discord_proxy_url",
        "telegram_proxy_url",
    ):
        raw = _val(getattr(settings, attr, "")) or ""
        if isinstance(raw, str):
            proxy_urls.extend(p.strip() for p in raw.split(",") if p.strip())
    for purl in proxy_urls:
        with contextlib.suppress(Exception):
            ppwd = make_url(purl).password
            if ppwd:
                candidates.append(ppwd)
    for dsn in (_val(getattr(settings, "database_url", "")), os.environ.get("DATABASE_URL", "")):
        if isinstance(dsn, str) and dsn:
            with contextlib.suppress(Exception):
                pwd = make_url(dsn).password
                if pwd:
                    candidates.append(pwd)
    return [c for c in candidates if isinstance(c, str) and len(c) >= 6]


class MaskingFormatter(logging.Formatter):
    """Mask the FINAL formatted string: message, %-args, exception and stack info.

    Filters run before ``Formatter.format`` populates ``exc_text``/``stack_info``,
    so only a formatter can guarantee tracebacks are redacted on every handler.
    """

    def format(self, record: logging.LogRecord) -> str:
        return mask_text(super().format(record))


def configure_logging(settings: Any, level: str = "INFO") -> None:
    """Configure structlog. Any known secret value in a log line is masked."""
    refresh_secrets(settings)

    def mask_secrets_processor(logger_: Any, method_name: str, event_dict: Any) -> Any:
        event = event_dict.get("event")
        if isinstance(event, str):
            event_dict["event"] = mask_text(event)
        for key, value in list(event_dict.items()):
            if isinstance(value, str):
                event_dict[key] = mask_text(value)
            elif isinstance(value, BaseException):
                event_dict[key] = mask_text(str(value))
            elif isinstance(value, (dict, list)):
                event_dict[key] = mask_sensitive(value)
        return event_dict

    class _SecretMaskFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            if isinstance(record.msg, str):
                record.msg = mask_text(record.msg)
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        mask_text(a) if isinstance(a, str) else a for a in record.args
                    )
                elif isinstance(record.args, dict):
                    record.args = {
                        k: (mask_text(v) if isinstance(v, str) else v)
                        for k, v in record.args.items()
                    }
            if isinstance(record.exc_text, str):
                record.exc_text = mask_text(record.exc_text)
            return True

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        log_dir = Path("logs")
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            log_dir / "bot.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handlers.append(fh)
    except OSError:
        pass

    logging.basicConfig(
        format="%(message)s",
        handlers=handlers,
        level=getattr(logging, level.upper(), logging.INFO),
        force=True,
    )
    mask_filter = _SecretMaskFilter()
    formatter = MaskingFormatter("%(message)s")
    for h in handlers:
        h.addFilter(mask_filter)
        h.setFormatter(formatter)

    structlog.configure(
        processors=[
            merge_contextvars,
            structlog.stdlib.filter_by_level,
            structlog.stdlib.add_logger_name,
            structlog.stdlib.add_log_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            mask_secrets_processor,
            structlog.processors.JSONRenderer(),
        ],
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} дн.")
    if hours:
        parts.append(f"{hours} ч.")
    if minutes:
        parts.append(f"{minutes} мин.")
    parts.append(f"{secs} сек.")
    return " ".join(parts)


def read_last_shutdown_info(
    log_path: Path | str = Path("logs/bot.log"), display_tz: str = "Europe/Moscow"
) -> dict[str, str]:
    """Inspect logs/bot.log for the most recent log timestamp prior to startup."""
    tz = ZoneInfo(display_tz)
    tz_label = "МСК" if display_tz == "Europe/Moscow" else display_tz
    now = datetime.now(UTC)
    started_str = now.astimezone(tz).strftime(f"%d.%m.%Y %H:%M:%S {tz_label}")
    path = Path(log_path)
    if not path.exists():
        return {
            "started_at": started_str,
            "last_seen": "Первый запуск (логов нет)",
            "downtime": "—",
            "reason": "Чистый старт",
        }
    last_entry: dict[str, Any] | None = None
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 65536))
            chunk = fh.read().decode("utf-8", errors="replace")
        lines = chunk.splitlines()
        for line in reversed(lines[-200:]):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
                if isinstance(data, dict) and data.get("timestamp"):
                    last_entry = data
                    break
            except json.JSONDecodeError:
                continue
    except OSError:
        pass

    if not last_entry:
        return {
            "started_at": started_str,
            "last_seen": "Нет предыдущих записей",
            "downtime": "—",
            "reason": "Чистый старт",
        }

    raw_ts = str(last_entry.get("timestamp", ""))
    event_name = str(last_entry.get("event", ""))
    reason = (
        "Плановая остановка"
        if event_name in {"bot_stopped", "container_stopped"}
        else f"Аварийное / внезапное отключение ({event_name or 'log'})"
    )
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        last_seen_str = dt.astimezone(tz).strftime(f"%d.%m.%Y %H:%M:%S {tz_label}")
        downtime_str = _format_duration((now - dt).total_seconds())
    except ValueError:
        last_seen_str = raw_ts
        downtime_str = "—"

    return {
        "started_at": started_str,
        "last_seen": last_seen_str,
        "downtime": downtime_str,
        "reason": reason,
    }
