"""Price chart renderer (matplotlib Agg; call via asyncio.to_thread).

Produces Russian-labelled charts: readable title (``Фаренгейт • Редкая • +0``),
space-separated Y ticks (``170 000``), ``ДД.ММ ЧЧ:ММ`` X labels and a legend
with the current lot, sale min/max/avg lines and the sales volume bars.
"""

from __future__ import annotations

import io
import math
from datetime import UTC, datetime

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker as mticker  # noqa: E402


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
) -> bytes:
    """Price history line + volume bars + min/max markers + current lot marker.

    ``daily`` rows are ``(timestamp-or-date, avg_price, volume)``; real
    timestamps keep intra-day points from collapsing into one vertical line.
    """
    fig, ax = plt.subplots(figsize=(8, 4), dpi=110)
    try:
        pts: list[tuple[float, float, int]] = []
        for raw in daily or []:
            ts = _as_ts(raw[0])
            if ts is None:
                continue
            pts.append((ts, float(raw[1]), int(raw[2])))
        pts.sort(key=lambda p: p[0])

        ax2: plt.Axes | None = None
        if pts:
            xs = [mdates.date2num(datetime.fromtimestamp(p[0], tz=UTC)) for p in pts]
            prices = [p[1] for p in pts]
            volumes = [p[2] for p in pts]

            ax.plot(
                xs,
                prices,
                marker="o",
                color="#3498db",
                linewidth=1.6,
                zorder=4,
                label="Средняя цена",
            )

            i_min, i_max = prices.index(min(prices)), prices.index(max(prices))
            if i_min != i_max or len(pts) == 1:
                ax.scatter(
                    [xs[i_max]],
                    [prices[i_max]],
                    marker="^",
                    color="#e74c3c",
                    s=70,
                    zorder=5,
                    label="Макс. цена продажи",
                )
                ax.scatter(
                    [xs[i_min]],
                    [prices[i_min]],
                    marker="v",
                    color="#2ecc71",
                    s=70,
                    zorder=5,
                    label="Мин. цена продажи",
                )
            else:  # min and max on the same point: single combined marker
                ax.scatter(
                    [xs[i_min]],
                    [prices[i_min]],
                    marker="o",
                    color="#2ecc71",
                    s=70,
                    zorder=5,
                    label="Мин./макс. цена продажи",
                )

            span = xs[-1] - xs[0]
            width = max(span / max(len(xs), 1) * 0.6, 1.0 / 1440.0)
            ax2 = ax.twinx()
            ax2.bar(
                xs,
                volumes,
                width=width,
                color="#bdc3c7",
                alpha=0.4,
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
            )

        if current_price is not None:
            raw_now = _as_ts(current_time)
            now_ts = mdates.date2num(datetime.fromtimestamp(raw_now, tz=UTC)) if raw_now is not None else (xs[-1] if pts else mdates.date2num(datetime.now(UTC)))
            ax.axhline(current_price, color="#e67e22", linestyle="--", linewidth=1.2)
            ax.scatter(
                [now_ts],
                [current_price],
                marker="D",
                color="#e67e22",
                s=70,
                zorder=6,
                label="Текущий лот (выкуп)",
            )
            ax.annotate(
                f"{round(current_price):,}".replace(",", " "),
                (now_ts, current_price),
                textcoords="offset points",
                xytext=(8, 6),
                fontsize=8,
                color="#e67e22",
                fontweight="bold",
                zorder=7,
            )

        ax.set_title(item_label, fontsize=11, fontweight="bold")
        ax.set_ylabel("Цена (₽)", fontsize=9)
        ax.yaxis.set_major_formatter(
            mticker.FuncFormatter(lambda v, _pos: f"{round(v):,}".replace(",", " "))
        )
        if ax2 is not None:
            ax.xaxis_date()
            fig.autofmt_xdate(rotation=30)
            ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=3, maxticks=7))
            ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m %H:%M"))
        ax.tick_params(labelsize=7)
        ax.grid(alpha=0.25, linestyle="--")
        if pts or current_price is not None:
            ax.margins(x=0.1, y=0.15)
        handles, labels = ax.get_legend_handles_labels()
        if ax2 is not None:
            h2, l2 = ax2.get_legend_handles_labels()
            handles += h2
            labels += l2
        if handles:
            ax.legend(handles, labels, fontsize=7, loc="best", framealpha=0.85)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        return buf.getvalue()
    finally:
        plt.close(fig)
