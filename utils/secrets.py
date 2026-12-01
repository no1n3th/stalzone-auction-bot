"""Secret masking helpers for logging (web-layer security module was removed)."""

from __future__ import annotations

from typing import Any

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
