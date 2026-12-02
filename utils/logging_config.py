"""structlog configuration: JSON renderer, correlation id, secret masking."""

from __future__ import annotations

import logging
import sys
from typing import Any

import structlog
from structlog.contextvars import merge_contextvars

MASK = "***"
_SENSITIVE_KEYS = {"password", "token", "secret", "authorization", "api_key", "apikey"}


def mask_sensitive(value: Any) -> Any:
    """Recursively redact values under sensitive-looking dict keys."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, val in value.items():
            if isinstance(key, str) and any(s in key.lower() for s in _SENSITIVE_KEYS):
                out[key] = MASK
            else:
                out[key] = mask_sensitive(val)
        return out
    if isinstance(value, list):
        return [mask_sensitive(v) for v in value]
    return value


def mask_text(text: str, secrets: list[str]) -> str:
    """Replace every known secret value occurring in ``text`` with a mask."""
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, MASK)
    return text


def _collect_secrets(settings: Any) -> list[str]:
    candidates = []
    for attr in (
        "client_secret",
        "client_id",
        "discord_webhook_url",
        "telegram_bot_token",
        "telegram_subscribe_secret",
        "database_url",
    ):
        candidates.append(getattr(settings, attr, None))
    for w in getattr(settings, "discord_webhooks", []) or []:
        candidates.append(w)
    return [c for c in candidates if isinstance(c, str) and len(c) >= 6]


def configure_logging(settings: Any, level: str = "INFO") -> None:
    """Configure structlog. Any known secret value in a log line is masked."""
    secrets = _collect_secrets(settings)

    def mask_secrets_processor(logger_: Any, method_name: str, event_dict: Any) -> Any:
        event = event_dict.get("event")
        if isinstance(event, str):
            event_dict["event"] = mask_text(event, secrets)
        for key, value in list(event_dict.items()):
            if isinstance(value, str):
                event_dict[key] = mask_text(value, secrets)
            elif isinstance(value, (dict, list)):
                event_dict[key] = mask_sensitive(value)
        return event_dict

    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=getattr(logging, level.upper(), logging.INFO),
    )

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
