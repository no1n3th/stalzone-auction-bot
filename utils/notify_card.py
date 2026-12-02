"""Canonical rarity map and lot-card builders shared by all channels.

Rarity colours/names follow the Stalzone item quality scale (``qlt`` 0..5):

* ``0`` — Обычный      — серый   ``#95A5A6``
* ``1`` — Необычный    — зелёный ``#2ECC71``
* ``2`` — Особый       — синий   ``#3498DB``
* ``3`` — Редкий       — фиолетово-розовый ``#B538D6``
* ``4`` — Исключительный — красный ``#E74C3C``
* ``5`` — Легендарный  — золотой ``#F1C40F``

The module also builds the canonical "fields" list of a profitable-lot card
(used verbatim by both Discord embeds and Telegram text cards) and resolves
item icon URLs from the EXBO GitHub database.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

#: GitHub raw base for the EXBO stalcraft-database icons tree
EXBO_ICONS_BASE = (
    "https://raw.githubusercontent.com/EXBO-Studio/stalcraft-database/main/ru/icons"
)

RARITY_MAP: dict[int, dict[str, Any]] = {
    0: {"name": "Обычный", "color": 0x95A5A6, "hex": "#95A5A6"},
    1: {"name": "Необычный", "color": 0x2ECC71, "hex": "#2ECC71"},
    2: {"name": "Особый", "color": 0x3498DB, "hex": "#3498DB"},
    3: {"name": "Редкий", "color": 0xB538D6, "hex": "#B538D6"},
    4: {"name": "Исключительный", "color": 0xE74C3C, "hex": "#E74C3C"},
    5: {"name": "Легендарный", "color": 0xF1C40F, "hex": "#F1C40F"},
}


def clamp_quality(quality: int | None) -> int:
    try:
        q = int(quality or 0)
    except (TypeError, ValueError):
        q = 0
    return max(0, min(q, 5))


def rarity_name(quality: int | None) -> str:
    """Russian rarity name: 2 -> ``Особый``, 3 -> ``Редкий`` etc."""
    return RARITY_MAP[clamp_quality(quality)]["name"]


def rarity_hex(quality: int | None) -> str:
    """``'#E74C3C'`` — for matplotlib / HTML."""
    return RARITY_MAP[clamp_quality(quality)]["hex"]


def rarity_int(quality: int | None) -> int:
    """``0xE74C3C`` — for the Discord embed colour."""
    return int(RARITY_MAP[clamp_quality(quality)]["color"])


def money(value: float | int | None) -> str:
    """Thousands separated by a plain space, no kopecks: ``4 000 000``."""
    if value is None:
        return "Н/Д"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "Н/Д"
    return f"{round(num):,.0f}".replace(",", " ")


def _pct_str(value: float | int | None) -> str:
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return "0.0"


def icon_url_for(item_id: str, category_path: str = "amulet") -> str:
    """Icon URL in the EXBO stalcraft-database GitHub repo (case-sensitive id)."""
    cat = (category_path or "amulet").strip("/")
    if not cat.startswith("amulet"):
        cat = f"amulet/{cat}"
    return f"{EXBO_ICONS_BASE}/{cat}/{item_id}.png"


def normalize_icon_url(url: str | None, item_id: str = "") -> str:
    """Rewrite any known DB icon URL to the canonical EXBO raw form."""
    if not url:
        return ""
    text = str(url)
    match = re.search(r"/icons/(?P<cat>.+?)/(?P<fid>[^/]+)\.png", text)
    if match and item_id:
        return icon_url_for(item_id, match.group("cat"))
    return text


LOT_CARD_TITLE = "Выгодный лот обнаружен"


def build_lot_card_fields(
    *,
    item_name: str,
    upgrade: int,
    quality: int,
    price: float,
    next_price: float | None,
    avg_price: float | None,
    fee_pct: float,
    db_records_count: int | None = None,
    has_own_avg: bool = True,
) -> list[dict[str, Any]]:
    """Strictly ordered Discord-embed fields for a profitable lot card."""
    fee_fmt = f"{fee_pct:g}"
    profit_next: float | None = None
    profit_next_pct: float | None = None
    if next_price is not None and price > 0:
        profit_next = round(next_price * (1 - fee_pct / 100.0) - price, 2)
        profit_next_pct = round(profit_next / price * 100.0, 1)

    if next_price is not None and profit_next is not None:
        profit_next_value = (
            f"**+{money(profit_next)} руб. (+{_pct_str(profit_next_pct)}%)**"
        )
    else:
        profit_next_value = "—"

    profit_avg_value = "+0"
    if has_own_avg and avg_price is not None and price > 0:
        net = round(avg_price * (1 - fee_pct / 100.0) - price, 2)
        pct = round(net / price * 100.0, 1)
        sign = "+" if net >= 0 else "-"
        profit_avg_value = f"{sign}{money(abs(net))} руб. ({_pct_str(pct)}%)"

    return [
        {
            "name": "Предмет",
            "value": f"`{item_name} (+{upgrade})`",
            "inline": False,
        },
        {
            "name": "Качество",
            "value": rarity_name(quality),
            "inline": False,
        },
        {
            "name": "Цена выкупа",
            "value": f"**{money(price)} руб.**",
            "inline": False,
        },
        {
            "name": "Следующий лот",
            "value": (
                f"{money(next_price)} руб." if next_price is not None else "Нет конкурентов"
            ),
            "inline": False,
        },
        {
            "name": f"Профит со следующего (-{fee_fmt}%)",
            "value": profit_next_value,
            "inline": False,
        },
        {
            "name": "Средняя цена (БД)",
            "value": (f"{money(avg_price)} руб." if avg_price is not None else "Н/Д"),
            "inline": True,
        },
        {
            "name": f"Профит от средней (-{fee_fmt}%)",
            "value": profit_avg_value,
            "inline": True,
        },
    ]


def footer_text(db_records_count: int | None, when: datetime | None = None) -> str:
    """``Мониторинг аукциона • База: N шт. • DD.MM.YYYY H:MM`` (no native timestamp)."""
    dt = (when or datetime.now(UTC)).astimezone(UTC)
    date_part = f"{dt.day}.{dt.month:02d}.{dt.year} {dt.hour}:{dt.minute:02d}"
    count = int(db_records_count or 0)
    return f"Мониторинг аукциона • База: {count} шт. • {date_part}"
