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

import re
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

#: GitHub raw base for the EXBO stalzone-database icons tree
#: (repo EXBO-Studio/stalzone-database, branch main).
EXBO_REPO = "EXBO-Studio/stalzone-database"
EXBO_REF = "main"
EXBO_ICONS_BASE = f"https://raw.githubusercontent.com/{EXBO_REPO}/{EXBO_REF}/ru/icons"

#: Canonical card timezone — live runs showed UTC times (13:06) instead of
#: Moscow time (16:06); every footer now renders in MSK unless overridden.
DEFAULT_DISPLAY_TZ = "Europe/Moscow"

#: Artefact icon sub-categories inside ``ru/icons/artefact/`` of the EXBO
#: stalzone-database repo (folder name is singular: ``artefact``, not
#: ``artefacts`` — using the wrong one made every artefact icon URL 404).
ARTEFACT_SUBCATEGORIES: tuple[str, ...] = (
    "biochemical",
    "electrophysical",
    "gravity",
    "other_arts",
    "thermal",
)

#: Repo-relative prefix for artefact icons: full paths look like
#: ``ru/icons/artefact/{sub_category}/{item_id}.png``.
ARTEFACT_ICON_PREFIX = "artefact"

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
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return "0.0"


def icon_path_for(item_id: str, category_path: str = "") -> str:
    """Full repo-relative icon path ``ru/icons/<category>/<id>.png``.

    There is NO default ``amulet`` folder any more: the live run showed
    ``.../ru/icons/amulet/y5vw.png`` returning 404 because artefact icons
    actually live under ``ru/icons/artefact/{sub_category}/{item_id}.png``
    (singular ``artefact``, five sub-categories: biochemical /
    electrophysical / gravity / other_arts / thermal).  The caller must
    supply the exact category path taken from the synced repository tree;
    an empty category yields ``ru/icons/{item_id}.png`` rather than a
    guessed (and broken) ``amulet`` path::

        icon_path_for("y5vw", "artefact/gravity")
        -> "ru/icons/artefact/gravity/y5vw.png"
    """
    cat = (category_path or "").strip("/")
    return f"ru/icons/{cat}/{item_id}.png" if cat else f"ru/icons/{item_id}.png"


def icon_url_for(item_id: str, category_path: str = "") -> str:
    """Icon URL in the EXBO stalzone-database GitHub repo (case-sensitive id).

    Built verbatim from the exact repo-relative path — for artefacts
    ``.../stalzone-database/main/ru/icons/artefact/{sub_category}/{item_id}.png``.
    No ``amulet`` fallback is applied: without a known category the id is
    simply placed directly under ``ru/icons/`` (the tree sync overwrites
    such guesses with the real path as soon as it completes).
    """
    return f"https://raw.githubusercontent.com/{EXBO_REPO}/{EXBO_REF}/{icon_path_for(item_id, category_path)}"


def artifact_icon_path(item_id: str, sub_category: str) -> str:
    """Full repo-relative artefact icon path for one sub-category.

    ``artifact_icon_path("y5vw", "gravity")`` ->
    ``"ru/icons/artefact/gravity/y5vw.png"``
    """
    return icon_path_for(item_id, f"{ARTEFACT_ICON_PREFIX}/{sub_category}")


def resolve_artifact_icon_path(
    item_id: str, tree_paths: list[str] | set[str] | None = None
) -> str:
    """Locate the artefact icon path inside a GitHub tree blob listing.

    Scans all blob paths under ``ru/icons/artefact/`` for
    ``/{item_id}.png`` and returns the exact repo-relative path found
    (e.g. ``ru/icons/artefact/gravity/y5vw.png``). Falls back to probing
    the five canonical sub-categories when the tree is unavailable or the
    file was not matched.
    """
    suffix = f"/{item_id}.png"
    prefix = f"ru/icons/{ARTEFACT_ICON_PREFIX}/"
    for path in tree_paths or []:
        text = str(path)
        if text.startswith(prefix) and text.endswith(suffix):
            middle = text[len(prefix) : -len(suffix)]
            # exactly one sub-category directory between artefact/ and file
            if middle and "/" not in middle:
                return text
    for sub in ARTEFACT_SUBCATEGORIES:
        candidate = f"{prefix}{sub}{suffix}"
        if tree_paths is None or candidate in tree_paths:
            return candidate
    return artifact_icon_path(item_id, ARTEFACT_SUBCATEGORIES[0])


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
    base_avg_price: float | None = None,
    no_db_sales: bool = False,
) -> list[dict[str, Any]]:
    """Strictly ordered Discord-embed fields for a profitable lot card.

    ``no_db_sales`` marks sharpened lots (+1..+15) that have zero sale rows
    in the DB for their exact ``(quality, upgrade)`` tier: the displayed
    average would really be somebody else's (stock +0) number, so the card
    shows ``Н/Д (нет продаж)`` instead of a misleading price.
    """
    fee_fmt = f"{fee_pct:g}"
    profit_next: float | None = None
    profit_next_pct: float | None = None
    if next_price is not None and price > 0:
        profit_next = round(next_price * (1 - fee_pct / 100.0) - price, 2)
        profit_next_pct = round(profit_next / price * 100.0, 1)

    if next_price is not None and profit_next is not None:
        profit_next_value = (
            f"**{signed_money(profit_next)} ({signed_pct(profit_next_pct)})**"
        )
    else:
        profit_next_value = "—"

    # Upgraded lots (+1..+14) usually have no own sale history: their
    # "avg_price" is really the stock (+0) average. Rendering that as a
    # "+0"-styled profit was shown truncated/misleading on live cards, so
    # such lots get an explicit human-readable marker instead.
    profit_avg_value = "Н/Д"
    if avg_price is not None and price > 0:
        net = round(avg_price * (1 - fee_pct / 100.0) - price, 2)
        pct = round(net / price * 100.0, 1)
        if has_own_avg:
            profit_avg_value = f"{signed_money(net)} ({signed_pct(pct)})"
        elif base_avg_price is not None and price > 0:
            # Sharpened lot whose avg_price was inherited from the stock (+0)
            # group: show an explicit human-readable marker with the markup
            # versus the +0 baseline instead of a misleading truncated "+0".
            markup = round((avg_price / base_avg_price - 1.0) * 100.0, 1)
            profit_avg_value = (
                f"Нет своей статистики (цена к базе +0 {signed_pct(markup)})"
            )
        else:
            profit_avg_value = "Н/Д (цена к стоку +0)"
    elif upgrade > 0:
        if base_avg_price is not None and price > 0:
            markup = round((price / base_avg_price - 1.0) * 100.0, 1)
            profit_avg_value = f"Нет своей статистики (цена к базе +0 {signed_pct(markup)})"
        else:
            profit_avg_value = "Н/Д (цена к стоку +0)"

    avg_value = f"{money(avg_price)} руб." if avg_price is not None else "Н/Д"
    if no_db_sales and upgrade > 0:
        # zero DB rows for this exact (quality, upgrade): any inherited stock
        # average belongs to +0, never to this sharpening — show an explicit
        # "no sales" marker instead of somebody else's price.
        avg_value = "Н/Д (нет продаж)"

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
            "value": avg_value,
            "inline": True,
        },
        {
            "name": f"Профит от средней (-{fee_fmt}%)",
            "value": profit_avg_value,
            "inline": True,
        },
    ]


def display_tz() -> ZoneInfo:
    """Card display timezone from settings (default ``Europe/Moscow``)."""
    name = DEFAULT_DISPLAY_TZ
    try:
        from config.settings import Settings

        candidate = str(Settings(_env_file=None).timezone or "").strip()
        if candidate:
            name = candidate
    except Exception:
        pass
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
    date_part = f"{local.day}.{local.month:02d}.{local.year} {local.hour}:{local.minute:02d}"
    count = int(db_records_count or 0)
    return f"Мониторинг аукциона • База: {count} шт. • {date_part}"
