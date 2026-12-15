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
#: Secrets shorter than this are not substring-masked (they corrupt JSON keys,
#: HTML attributes and plain numbers).  Such values are rejected at startup.
MIN_SECRET_LENGTH = 6
_SENSITIVE_KEYS = {"password", "token", "secret", "authorization", "api_key", "apikey"}

# scheme://user:password@host[:port] -> mask the password part of proxy URLs.
# The username is optional on purpose: ``socks5://:pass@host:1080`` carries a
# password with no user at all and must still be redacted.
URL_CREDENTIALS_RE = re.compile(
    r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]*://)(?P<user>[^:/@\s]*):(?P<password>[^@\s]*)@"
)
# Telegram bot tokens: ``<digits>:<35 chars>``.  A leading ``\b`` never matches
# inside ``https://api.telegram.org/bot<ID>:<secret>/sendMessage`` because the
# ``t`` of ``bot`` is a word character, so the token is matched either as a
# standalone value or right after the literal ``bot`` prefix.
TG_TOKEN_RE = re.compile(r"(?:(?<!\w)|(?<=\bbot))\d{8,10}:[A-Za-z0-9_-]{35}")
# Discord webhooks, with an optional ``/api/v<N>`` version segment; hosts may be
# uppercased by proxies / error pages, hence re.IGNORECASE.
DISCORD_WEBHOOK_RE = re.compile(
    r"https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/\d+/[\w-]+",
    re.IGNORECASE,
)

#: Public aliases kept for backwards compatibility with existing callers/tests.
_URL_CREDENTIALS_RE = URL_CREDENTIALS_RE
_TG_TOKEN_RE = TG_TOKEN_RE
_DISCORD_WEBHOOK_RE = DISCORD_WEBHOOK_RE

#: Live secret registry.  Mutable and module-level on purpose: ``refresh_secrets``
#: updates it IN PLACE so that already-bound structlog loggers (frozen by
#: ``cache_logger_on_first_use=True``) and long-lived handler filters pick up
#: rotated secrets without being rebuilt.
_SECRETS: list[str] = []


def get_secrets() -> list[str]:
    """Return the live secret registry (the same mutable list object)."""
    return _SECRETS


def refresh_secrets(settings: Any) -> list[str]:
    """Recompute the known secrets from ``settings`` and update the registry in place.

    The registry is REPLACED IN PLACE (``list[:] = ...``) so a rotated-away secret
    stops being masked everywhere, while every object that captured the same list
    (handler filters, frozen structlog processors) observes the update.

    Returns the registry list itself (never a copy).
    """
    _SECRETS[:] = _collect_secrets(settings)
    return _SECRETS


def _resolve_secrets(secrets: list[str] | None) -> list[str]:
    """Merge an explicitly passed secret list with the live registry."""
    if not secrets:
        return _SECRETS
    merged = list(secrets)
    for secret in _SECRETS:
        if secret not in merged:
            merged.append(secret)
    return merged


def mask_url_credentials(text: str) -> str:
    """Redact passwords inside URLs like ``socks5://user:pass@host:1080``.

    Returns ``socks5://user:***@host:1080`` so proxy strategies can be logged
    (rotation events, connection errors) without leaking credentials.
    """
    return _URL_CREDENTIALS_RE.sub(lambda m: f"{m.group('scheme')}{m.group('user')}:{MASK}@", text)


def mask_sensitive(value: Any, secrets: list[str] | None = None) -> Any:
    """Recursively redact values under sensitive-looking dict keys and string secrets.

    ``secrets`` is merged with the live registry; passing ``None`` (the common case
    for callers such as ``database.repositories.misc``) still masks every configured
    secret.
    """
    sec = _resolve_secrets(secrets)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, val in value.items():
            if isinstance(key, str) and any(s in key.lower() for s in _SENSITIVE_KEYS):
                out[key] = MASK
            else:
                out[key] = mask_sensitive(val, sec)
        return out
    if isinstance(value, list):
        return [mask_sensitive(v, sec) for v in value]
    if isinstance(value, str):
        return mask_text(value, sec)
    return value


def mask_text(text: str, secrets: list[str] | None = None) -> str:
    """Replace every known secret value or token/webhook URL occurring in ``text``.

    Never raises: on any unexpected failure the input is returned untouched (the
    patterns below are already proven non-throwing, this only guards exotic inputs).
    Masking is idempotent — running it twice yields the same string.
    """
    if not isinstance(text, str):
        return text
    try:
        text = mask_url_credentials(text)
        # Longest secrets first so overlapping values cannot leave a tail behind.
        for secret in sorted(_resolve_secrets(secrets), key=len, reverse=True):
            if secret and secret in text:
                text = text.replace(secret, MASK)
        text = TG_TOKEN_RE.sub(MASK, text)
        text = DISCORD_WEBHOOK_RE.sub(MASK, text)
    except Exception:  # pragma: no cover - defensive, mask_text must never raise
        return text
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
    return [c for c in candidates if isinstance(c, str) and len(c) >= MIN_SECRET_LENGTH]


class MaskingFormatter(logging.Formatter):
    """Formatter that redacts secrets from the FINAL formatted record.

    ``logging.Formatter.format`` fills in ``record.message``, the rendered
    ``exc_text`` traceback and the ``stack_info`` block only while formatting, so a
    filter running earlier cannot see any of them (and non-string ``%s`` arguments
    are stringified even later).  Masking the finished string is the only place
    where tracebacks and stack info are guaranteed to be covered.  Idempotent by
    construction: it delegates to :func:`mask_text`, whose output contains no
    secret substrings left.
    """

    def format(self, record: logging.LogRecord) -> str:
        return mask_text(super().format(record))


class _SecretMaskFilter(logging.Filter):
    """Cheap first pass on ``msg``/``args`` before the record is rendered.

    Tracebacks and stack info are NOT visible here (``Formatter.format`` fills them
    in later), so this filter is only an early optimisation — the real guarantee for
    exception text lives in :class:`MaskingFormatter`.  It additionally cleans
    ``exc_text``/``stack_info`` when an earlier handler already cached/rendered them,
    which keeps multi-handler orderings safe.
    """

    def filter(self, rec: logging.LogRecord) -> bool:
        try:
            if isinstance(rec.msg, str):
                rec.msg = mask_text(rec.msg)
            if rec.args:
                if isinstance(rec.args, tuple):
                    rec.args = tuple(mask_text(a) if isinstance(a, str) else a for a in rec.args)
                elif isinstance(rec.args, dict):
                    rec.args = {
                        k: (mask_text(v) if isinstance(v, str) else v) for k, v in rec.args.items()
                    }
            if isinstance(rec.exc_text, str):
                rec.exc_text = mask_text(rec.exc_text)
            if isinstance(rec.stack_info, str):
                rec.stack_info = mask_text(rec.stack_info)
        except Exception:  # pragma: no cover - a filter must never break logging
            return True
        return True


def _install_masking(handler: logging.Handler) -> None:
    """Attach the early masking filter and the final masking formatter to ``handler``.

    Idempotent: an already protected handler keeps exactly one filter instance and
    its existing (possibly custom) :class:`MaskingFormatter` subclass.
    """
    for f in handler.filters:
        if isinstance(f, _SecretMaskFilter):
            return
    handler.addFilter(_SecretMaskFilter())
    if not isinstance(handler.formatter, MaskingFormatter):
        base = handler.formatter
        fmt = getattr(base, "_fmt", None) or "%(message)s"
        datefmt = getattr(base, "datefmt", None)
        handler.setFormatter(MaskingFormatter(fmt=fmt, datefmt=datefmt))


def protect_handler(handler: logging.Handler) -> logging.Handler:
    """Install secret masking (filter + final-string formatter) on ``handler``.

    Public so that any handler created elsewhere (test harnesses, third-party
    loggers) can be protected without duplicating the patterns or the filter.
    Returns the same handler for chaining.
    """
    _install_masking(handler)
    return handler


def configure_logging(settings: Any, level: str = "INFO") -> None:
    """Configure structlog. Any known secret value in a log line is masked.

    Secrets live in the module-level registry (:func:`refresh_secrets`), which is
    updated in place — handlers/filters and already-bound structlog loggers keep
    working after a secret rotation without reconfiguration.
    """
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

    for h in handlers:
        _install_masking(h)
    logging.basicConfig(
        format="%(message)s",
        handlers=handlers,
        level=getattr(logging, level.upper(), logging.INFO),
        force=True,
    )
    # basicConfig installs its own plain formatter; re-attach ours so every
    # handler ends up masking the fully rendered record.
    for h in handlers:
        _install_masking(h)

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
    log_path: Path | str = Path("logs/bot.log"),
    tz_name: str | None = None,
) -> dict[str, str]:
    """Inspect logs/bot.log for the most recent log timestamp prior to startup.

    ``tz_name`` optionally overrides the display timezone (IANA name, e.g.
    ``"UTC"``); the default remains Europe/Moscow.  Returned keys are unchanged.
    """
    msk = ZoneInfo(tz_name) if tz_name else ZoneInfo("Europe/Moscow")
    tz_label = "МСК" if not tz_name or tz_name == "Europe/Moscow" else f" ({tz_name})"
    now = datetime.now(UTC)
    started_str = now.astimezone(msk).strftime(f"%d.%m.%Y %H:%M:%S {tz_label}")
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
        last_seen_str = dt.astimezone(msk).strftime(f"%d.%m.%Y %H:%M:%S {tz_label}")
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
