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
item icon URLs from the EXBO GitHub database. Card timestamps are rendered in
the configured display timezone (MSK, ``Europe/Moscow``, by default).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from config.icons import (
    _LEGACY_ICON_PREFIX as _LEGACY_ICON_PREFIX,
)
from config.icons import (
    ARTEFACT_ICON_DIR as ARTEFACT_ICON_DIR,
)
from config.icons import (
    ARTEFACT_ICON_PREFIX as ARTEFACT_ICON_PREFIX,
)
from config.icons import (
    ARTEFACT_ICONS_RAW_BASE as ARTEFACT_ICONS_RAW_BASE,
)
from config.icons import (
    ARTEFACT_SUBCATEGORIES as ARTEFACT_SUBCATEGORIES,
)
from config.icons import (
    EXBO_ICONS_BASE as EXBO_ICONS_BASE,
)
from config.icons import (
    EXBO_REF as EXBO_REF,
)
from config.icons import (
    EXBO_REPO as EXBO_REPO,
)
from config.icons import (
    ICONS_DIR as ICONS_DIR,
)
from config.icons import (
    _normalize_icon_prefix as _normalize_icon_prefix,
)
from config.icons import (
    artifact_icon_path as artifact_icon_path,
)
from config.icons import (
    artifact_icon_url as artifact_icon_url,
)
from config.icons import (
    icon_category_for_id as icon_category_for_id,
)
from config.icons import (
    icon_path_for as icon_path_for,
)
from config.icons import (
    icon_url_for as icon_url_for,
)
from config.icons import (
    normalize_icon_url as normalize_icon_url,
)
from config.icons import (
    resolve_artifact_icon_path as resolve_artifact_icon_path,
)

DEFAULT_DISPLAY_TZ = "Europe/Moscow"

#: Artefact icon sub-categories inside ``global/icons/artefact/`` of the EXBO
#: stalzone-database repo (folder name is singular: ``artefact``, not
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
    return str(RARITY_MAP[clamp_quality(quality)]["name"])


def rarity_hex(quality: int | None) -> str:
    """``'#E74C3C'`` — for matplotlib / HTML."""
    return str(RARITY_MAP[clamp_quality(quality)]["hex"])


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


def _num(value: float | int | None) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def signed_money(value: float | int | None) -> str:
    """Signed rouble amount without the broken ``+-`` prefix.

    * ``val > 0``  -> ``+155 руб.``
    * ``val < 0``  -> ``-5750 руб.`` (never ``+-5750``)
    * ``val == 0`` -> ``0 руб.`` (never ``+0``)
    """
    num = _num(value)
    if num is None:
        return "Н/Д"
    if num > 0:
        return f"+{money(num)} руб."
    if num < 0:
        return f"-{money(abs(num))} руб."
    # zero profit renders as the compact "+0" marker — never "+-0"/"+0 руб."
    return "+0"


def signed_pct(value: float | int | None, decimals: int = 1) -> str:
    """Signed percentage without the broken ``+-`` prefix.

    ``+22.1%`` / ``-2.7%`` / ``0.0%`` — the sign comes from the number
    itself, so negatives never render as ``+-2.7%``.
    """
    num = _num(value)
    if num is None:
        return "0%"
    if num < 0:
        # sign comes from the number itself: "-2.7%", never "+-2.7%"
        return f"-{abs(num):.{decimals}f}%"
    if num > 0:
        return f"+{num:.{decimals}f}%"
    return f"{num:.{decimals}f}%"


def _pct_str(value: float | int | None) -> str:
    if value is None:
        return "0.0"
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return "0.0"


LOT_CARD_TITLE = "Выгодный лот обнаружен"


def format_lot_age(start_time: datetime | None, detected_at: datetime | None = None) -> str:
    if start_time is None:
        return "\u041d/\u0414"
    st = start_time if start_time.tzinfo is not None else start_time.replace(tzinfo=UTC)
    now = detected_at or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    age_sec = max(0, int((now - st).total_seconds()))
    hours, rem = divmod(age_sec, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        label = f"{hours} \u0447. {minutes} \u043c\u0438\u043d."
    elif minutes > 0:
        label = f"{minutes} \u043c\u0438\u043d. {secs} \u0441\u0435\u043a."
    else:
        label = f"{secs} \u0441\u0435\u043a."
    return f"\u26a1 {label}" if age_sec <= 60 else label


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
    base_avg_price: float | None = None,
    no_db_sales: bool = False,
    min_sample_size: int | None = None,
    lot_points: int | None = None,
    start_time: datetime | None = None,
    detected_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Strictly ordered Discord-embed fields for a profitable lot card.

    ``no_db_sales`` marks sharpened lots (+1..+15) that have zero sale rows
    in the DB for their exact ``(quality, upgrade)`` tier: the displayed
    average would really be somebody else's (stock +0) number, so the card
    shows ``Н/Д (нет продаж)`` instead of a misleading price.

    ``min_sample_size`` (порог достаточности выборки ``Settings.min_sample_size``, 10 by default) gates the DB
    average: while a group collected fewer than ``min_sample_size`` sales,
    its ``avg_price`` is statistically meaningless and must not be rendered
    as a real baseline — the card shows ``Н/Д (нет продаж)`` at 0 rows and
    ``Н/Д (база: X/10)`` for a partially filled buffer.
    """
    fee_fmt = f"{fee_pct:g}"
    profit_next: float | None = None
    profit_next_pct: float | None = None
    if next_price is not None and price > 0:
        profit_next = round(next_price * (1 - fee_pct / 100.0) - price, 2)
        profit_next_pct = round(profit_next / price * 100.0, 1)

    if next_price is not None and profit_next is not None:
        profit_next_value = f"**{signed_money(profit_next)} ({signed_pct(profit_next_pct)})**"
    else:
        profit_next_value = "—"

    avg_value = f"{money(avg_price)} руб." if avg_price is not None else "Н/Д"
    samples = int(db_records_count or 0)
    insufficient = min_sample_size is not None and samples < int(min_sample_size)
    missing_own_stats = upgrade > 0 and (no_db_sales or not has_own_avg or insufficient)
    if missing_own_stats:
        # zero DB rows / insufficient own sale statistics for this exact
        # (quality, upgrade) tier: any inherited average belongs to the stock
        # (+0) group, never to this sharpening — show an explicit "no sales"
        # marker instead of somebody else's price. A partially filled ring
        # buffer (1..min_sample_size-1 rows) renders its progress marker
        # "Н/Д (база: X/10)": the DB average is NOT used until min_sample_size (10)
        # sales are collected.
        if samples <= 0:
            avg_value = "Н/Д (нет продаж)"
        elif min_sample_size is not None and int(min_sample_size) > 0:
            avg_value = f"Н/Д (база: {samples}/{int(min_sample_size)})"
        else:
            avg_value = f"Н/Д (база: {samples} шт.)"

    # Upgraded lots (+1..+15) without their own sale history must NEVER get
    # the stock (+0) average rendered as their own profit line: live cards
    # showed misleading strings like "Нет своей статистики (цена к базе +0
    # 0.0%)" / "Н/Д (цена к стоку +0)". Such lots simply display "Н/Д".
    profit_avg_value = "Н/Д"
    if avg_price is not None and price > 0 and not missing_own_stats:
        net = round(avg_price * (1 - fee_pct / 100.0) - price, 2)
        pct = round(net / price * 100.0, 1)
        profit_avg_value = f"{signed_money(net)} ({signed_pct(pct)})"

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
            "value": (f"{money(next_price)} руб." if next_price is not None else "Нет конкурентов"),
            "inline": False,
        },
        {
            "name": f"Профит со следующего (-{fee_fmt}%)",
            "value": profit_next_value,
            "inline": False,
        },
        {
            "name": "Средняя цена (БД)",
            "value": avg_value,
            "inline": True,
        },
        {
            "name": f"Профит от средней (-{fee_fmt}%)",
            "value": profit_avg_value,
            "inline": True,
        },
        {
            "name": "Рейтинг лота",
            "value": f"{int(lot_points)}/20" if lot_points is not None else "—",
            "inline": True,
        },
        {
            "name": "Возраст лота",
            "value": format_lot_age(start_time, detected_at),
            "inline": True,
        },
    ]


_CONFIGURED_TZ: str | None = None


def set_default_timezone(tz: str) -> None:
    global _CONFIGURED_TZ
    _CONFIGURED_TZ = str(tz or "").strip() or None


def display_tz() -> ZoneInfo:
    """Card display timezone from settings (default ``Europe/Moscow``)."""
    name = _CONFIGURED_TZ or DEFAULT_DISPLAY_TZ
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo(DEFAULT_DISPLAY_TZ)


def footer_text(
    db_records_count: int | None,
    when: datetime | None = None,
    tz: ZoneInfo | str | None = None,
) -> str:
    """``Мониторинг аукциона • База: N шт. • DD.MM.YYYY H:MM`` (no native timestamp).

    Times are always rendered in the display timezone (MSK by default):
    a UTC-detected ``13:06`` becomes ``16:06`` on the card.
    """
    dt = when or datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    zone: ZoneInfo
    if tz is None:
        zone = display_tz()
    elif isinstance(tz, str):
        zone = ZoneInfo(tz)
    else:
        zone = tz
    local = dt.astimezone(zone)
    date_part = (
        f"{local.day:02d}.{local.month:02d}.{local.year} {local.hour:02d}:{local.minute:02d}"
    )
    count = int(db_records_count or 0)
    return f"Мониторинг аукциона • База: {count} шт. • {date_part}"
