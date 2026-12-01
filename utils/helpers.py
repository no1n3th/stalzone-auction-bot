"""Utility helpers."""


def format_price(val: float) -> str:
    """Human-readable price formatting."""
    return f"{int(val):_}".replace("_", " ") + " руб."


def safe_str(exc: BaseException) -> str:
    """str() that never raises.

    aiohttp >= 3.13 ClientResponseError.__str__ dereferences
    request_info.real_url; with request_info=None that raises
    AttributeError. This helper guards logging against that.
    """
    try:
        return str(exc)
    except Exception:
        return f"{type(exc).__name__}(status={getattr(exc, 'status', None)})"
