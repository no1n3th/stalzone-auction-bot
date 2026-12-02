"""Human-readable formatting helpers shared by all notification channels.

Prices are rendered with thin-space thousands separators and the ``₽`` sign
without trailing ``.0`` (``1 650 000 ₽``), percentages always keep one digit
(``+78.1%``).
"""

from __future__ import annotations

import math


def format_price(value: float | int | None, *, currency: str = "₽") -> str:
    """``1650000.0`` -> ``"1 650 000 ₽"``; ``None``/NaN -> ``"Н/Д"``."""
    if value is None:
        return "Н/Д"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "Н/Д"
    if math.isnan(num) or math.isinf(num):
        return "Н/Д"
    rounded = round(num)
    text = f"{rounded:,}".replace(",", " ")
    if num < 0:
        text = "-" + text.lstrip("-")
    return f"{text} {currency}" if currency else text


def format_pct(value: float | int | None, *, signed: bool = True) -> str:
    """``78.06`` -> ``"+78.1%"``; ``None``/NaN -> ``"Н/Д"``."""
    if value is None:
        return "Н/Д"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "Н/Д"
    if math.isnan(num) or math.isinf(num):
        return "Н/Д"
    sign = "+" if (signed and num >= 0) else ""
    return f"{sign}{num:.1f}%"
