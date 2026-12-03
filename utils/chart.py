"""Price chart renderer (matplotlib Agg; call via asyncio.to_thread).

Stalzone dark-theme cards: background ``#18191C``, plot area ``#202225``,
dashed ``#2F3136`` grid, light-grey axis text. The price line, markers and a
soft ``fill_between`` band use the item rarity colour (``#3498DB`` Особый,
``#B538D6`` Редкий, ``#E74C3C`` Исключительный ... — see utils.notify_card),
the current buyout is a bright dashed horizontal with a price badge, and the
sales-volume bars stay unobtrusive (``alpha=0.22``) on a twin axis.

Titles are human-readable (``Кристалл Изнанки • Исключительный (+15)``); the
X axis picks its date format from the data span (``%d.%m %H:%M`` under two
days, otherwise ``%d.%m``) and caps tick count so labels never duplicate.
"""

from __future__ import annotations

import io
import math
from datetime import UTC, datetime

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
from matplotlib.axes import Axes  # noqa: E402
from matplotlib.backends.backend_agg import FigureCanvasAgg  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402

def _new_canvas(figsize=(8, 4), dpi=110):
    fig = Figure(figsize=figsize, dpi=dpi)
    FigureCanvasAgg(fig)
    return fig, fig.subplots()
import matplotlib.ticker as mticker  # noqa: E402

#: Stalzone dark palette
BG_COLOR = "#18191C"        # figure background
AXES_BG = "#202225"         # plot area background
GRID_COLOR = "#2F3136"      # grid lines / spines
TEXT_PRIMARY = "#DCDDDE"    # titles, axis labels
TEXT_SECONDARY = "#B9BBBE"  # tick labels, legend
CURRENT_LOT_COLOR = "#F39C12"  # buyout dashed line + badge
VOLUME_COLOR = "#8E9297"       # translucent volume bars

#: Hard cap for a single volume bar (matplotlib date units = days). Without it
#: a few clustered sale points merge into one giant grey rectangle covering
#: the whole plot area.
MAX_BAR_WIDTH_DAYS = 0.4

#: Minimum number of aggregated time buckets required to render a chart at
#: all. Live bug: 35 sales inside ONE day collapsed to a single point — no
#: line, no X label, one screen-wide grey volume bar and a Y axis starting at
#: zero. With fewer than this many buckets ``render_price_chart`` returns
#: ``None`` and no image is attached to the notification.
MIN_CHART_BUCKETS = 4

#: Relative Y-axis padding around the real price range (10 %). The axis must
#: never start at zero: price wiggles between e.g. 480k and 520k have to be
#: visible on the chart.
Y_AXIS_PAD_RATIO = 0.10


def aggregate_price_buckets(
    daily: list[tuple[object, float, int]],
) -> list[tuple[datetime, float, int]]:
    """Adaptively group ``(timestamp, avg_price, volume)`` rows into buckets.

    Collapsing granularity depends on the observed time span so a real
    intra-day history never degenerates into one column:

    * span < 3 h   -> 10-minute buckets (labels ``%H:%M``);
    * span < 48 h  -> hourly buckets (labels ``%H:%M``);
    * otherwise    -> daily buckets (labels ``%d.%m``).

    Prices are weighted-averaged by volume inside each bucket; the bucket
    timestamp is the start of its time slot. Rows with unparseable
    timestamps are dropped (the caller decides what to do with them).
    """
    pts: list[tuple[float, float, int]] = []
    for raw in daily or []:
        ts = _as_ts(raw[0])
        if ts is None:
            continue
        pts.append((ts, float(raw[1]), max(1, int(raw[2]))))
    if not pts:
        return []
    pts.sort(key=lambda p: p[0])
    span_h = (pts[-1][0] - pts[0][0]) / 3600.0
    if span_h < 3.0:
        step_s = 600.0  # 10 minutes
    elif span_h < 48.0:
        step_s = 3600.0  # hour
    else:
        step_s = 86400.0  # day
    # Drop explicit overpay outliers (price > 3 x median of the whole sample)
    # BEFORE bucketing, once there are enough raw points to trust the median;
    # a single 50M flip among ~100k sales must not spike the chart line nor
    # its Y axis. If every point were flagged (degenerate sample) keep them
    # all so the caller still gets a usable series instead of an empty one.
    med = _median_of([p for _, p, _ in pts])
    if len(pts) >= 4 and med > 0:
        outlier_cap = 3.0 * med
        kept_pts = [row for row in pts if row[1] <= outlier_cap]
        if kept_pts:
            pts = kept_pts
    buckets: dict[int, list[tuple[float, int]]] = {}
    order: list[int] = []
    for ts, price, vol in pts:
        key = int(ts // step_s)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append((price, vol))
    out: list[tuple[datetime, float, int]] = []
    for key in sorted(order):
        rows = buckets[key]
        total = sum(v for _, v in rows)
        if total <= 0:  # defensive: never divide by zero on empty/zero-volume
            continue
        avg = sum(p * v for p, v in rows) / total
        slot_start = key * step_s
        out.append(
            (
                datetime.fromtimestamp(slot_start, tz=UTC),
                round(avg, 2),
                int(total),
            )
        )
    return out


def _median_of(vals: list[float]) -> float:
    """Plain median of an unsorted list (empty -> 0.0)."""
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    if n % 2:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


class _UniqueDateFormatter(mdates.DateFormatter):
    """DateFormatter that blanks out labels duplicating the previous tick."""

    def __call__(self, x, pos=None):
        label = super().__call__(x, pos)
        if pos is not None and getattr(self, "_last_label", None) == label:
            return ""
        self._last_label = label
        return label

    @staticmethod
    def format_date(x, locator=None):  # pragma: no cover - API compat
        return mdates.DateFormatter.format_date(x, locator)


def _unique_tick_positions(xs: list[float], fmt: str, max_ticks: int = 6) -> list[float]:
    """Pick at most ``max_ticks`` data points whose formatted labels are unique.

    Guarantees the X axis never shows duplicated labels like
    ``01.12 01.12 02.12 02.12 02.12``; falls back to the first/last point when
    every sample collapses into a single timestamp.
    """
    if not xs:
        return []
    picked: list[float] = []
    seen: set[str] = set()
    step = max(1, math.ceil(len(xs) / max_ticks))
    for i in range(0, len(xs), step):
        label = matplotlib.dates.num2date(xs[i]).strftime(fmt)
        if label not in seen:
            seen.add(label)
            picked.append(xs[i])
    last_label = matplotlib.dates.num2date(xs[-1]).strftime(fmt)
    if xs[-1] not in picked and last_label not in seen:
        picked.append(xs[-1])
    return picked or [xs[0]]


def _apply_dark_theme(fig: plt.Figure, ax: plt.Axes, ax2: Axes | None = None) -> None:
    """Paint the whole figure in the Stalzone dark theme."""
    fig.patch.set_facecolor(BG_COLOR)
    for axis in (ax, ax2):
        if axis is None:
            continue
        axis.set_facecolor(AXES_BG)
        axis.tick_params(
            colors=TEXT_SECONDARY,
            labelcolor=TEXT_SECONDARY,
        )
        axis.yaxis.label.set_color(TEXT_PRIMARY)
        axis.xaxis.label.set_color(TEXT_PRIMARY)
        axis.title.set_color(TEXT_PRIMARY)
        for spine in axis.spines.values():
            spine.set_color(GRID_COLOR)
            spine.set_linewidth(0.8)


def _as_ts(value: object) -> float | None:
    """Coerce a date label / datetime / epoch number to a unix timestamp."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        return num if math.isfinite(num) else None
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            naive = datetime.strptime(text[: len(datetime.now().strftime(fmt))], fmt)
            return naive.replace(tzinfo=UTC).timestamp()
        except ValueError:
            continue
    try:  # ISO with timezone / fractional seconds
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def render_price_chart(
    item_label: str,
    daily: list[tuple[object, float, int]],
    current_price: float | None = None,
    current_time: object | None = None,
    rarity_color: str = "#3498DB",
) -> bytes | None:
    """Price history line + volume bars + min/max markers + current lot marker.

    ``daily`` rows are ``(timestamp-or-date, avg_price, volume)``; real
    timestamps keep intra-day points from collapsing into one vertical line.
    The rows are first adaptively bucketed (10 min / hour / day depending on
    the observed span, see :func:`aggregate_price_buckets`); when fewer than
    ``MIN_CHART_BUCKETS`` time buckets remain the chart carries no signal and
    ``None`` is returned so the caller skips attaching an image entirely
    (live bug: 35 same-day sales rendered as one lonely point with a
    screen-wide grey volume bar).
    ``item_label`` is a human-readable title (``Кристалл Изнанки •
    Исключительный (+15)``); ``rarity_color`` tints the price curve, its
    markers and the translucent area fill to match the item rarity.
    """
    buckets = aggregate_price_buckets(daily)
    if len(buckets) < MIN_CHART_BUCKETS:
        return None
    fig, ax = _new_canvas(figsize=(8, 4), dpi=110)
    try:
        pts: list[tuple[float, float, int]] = [
            (dt.timestamp(), float(price), int(vol)) for dt, price, vol in buckets
        ]
        pts.sort(key=lambda p: p[0])

        ax2: plt.Axes | None = None
        xs: list[float] = []
        if pts:
            xs = [mdates.date2num(datetime.fromtimestamp(p[0], tz=UTC)) for p in pts]
            prices = [p[1] for p in pts]
            volumes = [p[2] for p in pts]

            ax.fill_between(xs, prices, alpha=0.15, color=rarity_color, zorder=2)
            ax.plot(
                xs,
                prices,
                marker="o",
                color=rarity_color,
                linewidth=1.8,
                markersize=4,
                zorder=4,
                label="Средняя цена",
            )

            i_min, i_max = prices.index(min(prices)), prices.index(max(prices))
            flat_prices = min(prices) == max(prices)
            if flat_prices or i_min == i_max:
                # One point / identical prices: a single combined marker on the
                # clean average line — no triangles stacked on each other.
                ax.scatter(
                    [xs[i_min]],
                    [prices[i_min]],
                    marker="o",
                    color="#2ECC71",
                    s=70,
                    zorder=5,
                    label="Мин./макс. цена продажи",
                )
            else:
                ax.scatter(
                    [xs[i_max]],
                    [prices[i_max]],
                    marker="^",
                    color="#E74C3C",
                    s=70,
                    zorder=5,
                    label="Макс. цена продажи",
                )
                ax.scatter(
                    [xs[i_min]],
                    [prices[i_min]],
                    marker="v",
                    color="#2ECC71",
                    s=70,
                    zorder=5,
                    label="Мин. цена продажи",
                )

            # Volume bar width: median gap between points x0.45, floored at one
            # minute and hard-capped so a handful of clustered points never
            # turns into one giant grey rectangle spanning the whole plot
            # (live bug: single-day dumps rendered one screen-wide bar).
            if len(xs) > 1:
                gaps = sorted(b - a for a, b in zip(xs, xs[1:], strict=False) if b > a)
                step = gaps[len(gaps) // 2] if gaps else (xs[-1] - xs[0]) or 1.0
            else:
                step = 1.0
            width = min(max(step * 0.45, 1.0 / 1440.0), MAX_BAR_WIDTH_DAYS)
            ax2 = ax.twinx()
            ax2.bar(
                xs,
                volumes,
                width=width,
                color=VOLUME_COLOR,
                alpha=0.22,
                zorder=1,
                label="Объём продаж",
            )
            ax2.set_ylabel("Объём (шт.)", fontsize=8)
            ax2.tick_params(labelsize=7)
            ax2.set_ylim(bottom=0)
        else:
            ax.text(
                0.5,
                0.5,
                "История продаж пуста",
                ha="center",
                va="center",
                transform=ax.transAxes,
                fontsize=10,
                color=TEXT_SECONDARY,
            )

        if current_price is not None:
            raw_now = _as_ts(current_time)
            if raw_now is not None:
                now_ts = mdates.date2num(datetime.fromtimestamp(raw_now, tz=UTC))
            elif xs:
                now_ts = xs[-1]
            else:
                now_ts = mdates.date2num(datetime.now(UTC))
            ax.axhline(
                current_price,
                color=CURRENT_LOT_COLOR,
                linestyle="--",
                linewidth=1.3,
                zorder=3,
            )
            ax.scatter(
                [now_ts],
                [current_price],
                marker="D",
                color=CURRENT_LOT_COLOR,
                s=70,
                zorder=6,
                label="Текущий лот (выкуп)",
            )
            ax.annotate(
                f"{round(current_price):,} руб.".replace(",", " "),
                (now_ts, current_price),
                textcoords="offset points",
                xytext=(8, 6),
                fontsize=8,
                color=TEXT_PRIMARY,
                fontweight="bold",
                zorder=7,
                bbox={
                    "facecolor": CURRENT_LOT_COLOR,
                    "edgecolor": "none",
                    "alpha": 0.9,
                    "boxstyle": "round,pad=0.25",
                },
            )

        ax.set_title(item_label, fontsize=11, fontweight="bold", pad=10)
        ax.set_ylabel("Цена (₽)", fontsize=9)
        ax.yaxis.set_major_formatter(
            mticker.FuncFormatter(lambda v, _pos: f"{round(v):,}".replace(",", " "))
        )
        # Y axis must NEVER start at zero (live bug: prices around 30M were
        # flattened against a 0 baseline). Scale it to the real data range
        # with ~10 % padding so price wiggles stay visible.
        all_vals = [p[1] for p in pts]
        if current_price is not None:
            all_vals.append(float(current_price))
        if all_vals:
            lo, hi = min(all_vals), max(all_vals)
            pad = max((hi - lo) * Y_AXIS_PAD_RATIO, max(hi * 0.03, 1.0))
            ax.set_ylim(max(0.0, lo - pad), hi + pad)
        if ax2 is not None:
            ax.xaxis_date()
            # Day-fraction span: < 48 h -> "%H:%M", otherwise unique "%d.%m".
            # A custom locator/formatter pair guarantees no duplicated tick
            # labels (live bug: "01.12 01.12 02.12 02.12 02.12").
            data_span = (xs[-1] - xs[0]) if len(xs) > 1 else 0.0
            fmt = "%H:%M" if 0 < data_span < 2.0 else "%d.%m"
            ticks = _unique_tick_positions(xs, fmt)
            ax.xaxis.set_major_locator(mticker.FixedLocator(ticks))
            ax.xaxis.set_major_formatter(_UniqueDateFormatter(fmt))
            ax.xaxis.set_minor_locator(mticker.NullLocator())
            # Explicit xlim with ~8 % edge padding keeps markers/badges from
            # being clipped while guaranteeing first/last X labels render.
            if len(xs) > 1:
                margin = (xs[-1] - xs[0]) * 0.08
                ax.set_xlim(xs[0] - margin, xs[-1] + margin)
            else:
                ax.set_xlim(xs[0] - 0.5, xs[0] + 0.5)
        ax.tick_params(labelsize=7)
        ax.grid(True, which="major", linestyle="--", linewidth=0.5, color=GRID_COLOR, alpha=0.9)
        ax.set_axisbelow(True)
        _apply_dark_theme(fig, ax, ax2)
        handles, labels = ax.get_legend_handles_labels()
        if ax2 is not None:
            h2, l2 = ax2.get_legend_handles_labels()
            handles += h2
            labels += l2
        if handles:
            legend = ax.legend(
                handles,
                labels,
                fontsize=7,
                loc="best",
                facecolor=AXES_BG,
                edgecolor=GRID_COLOR,
                labelcolor=TEXT_SECONDARY,
                framealpha=0.9,
            )
            legend.get_title().set_color(TEXT_SECONDARY)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        return buf.getvalue()
    finally:
        pass
