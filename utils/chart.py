"""Price chart renderer (matplotlib Agg; call via asyncio.to_thread)."""

from __future__ import annotations

import io

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt


def render_price_chart(
    item_label: str,
    daily: list[tuple[str, float, int]],
    current_price: float | None = None,
) -> bytes:
    """Price history line + volume bars + min/max markers + current lot marker."""
    fig, ax = plt.subplots(figsize=(8, 4), dpi=110)
    try:
        if daily:
            days = [d for d, _, _ in daily]
            prices = [p for _, p, _ in daily]
            volumes = [v for _, _, v in daily]
            x = list(range(len(days)))

            ax.plot(x, prices, marker="o", color="#3498db", linewidth=1.6, label="avg price")
            ax.set_xticks(x[:: max(1, len(x) // 8)])
            ax.set_xticklabels(days[:: max(1, len(x) // 8)], rotation=30, fontsize=7)

            if prices:
                i_min, i_max = prices.index(min(prices)), prices.index(max(prices))
                ax.scatter(
                    [i_min],
                    [prices[i_min]],
                    marker="v",
                    color="#2ecc71",
                    s=70,
                    zorder=5,
                    label="min",
                )
                ax.scatter(
                    [i_max],
                    [prices[i_max]],
                    marker="^",
                    color="#e74c3c",
                    s=70,
                    zorder=5,
                    label="max",
                )

            ax2 = ax.twinx()
            ax2.bar(x, volumes, color="#bdc3c7", alpha=0.4, label="volume")
            ax2.set_ylabel("volume", fontsize=8)
            ax2.tick_params(labelsize=7)

            if current_price is not None:
                ax.axhline(current_price, color="#e67e22", linestyle="--", linewidth=1.2)
                ax.scatter(
                    [len(x) - 1],
                    [current_price],
                    marker="D",
                    color="#e67e22",
                    s=60,
                    zorder=6,
                    label="current lot",
                )
        else:
            ax.text(0.5, 0.5, "no history yet", ha="center", va="center", transform=ax.transAxes)

        ax.set_title(item_label, fontsize=10)
        ax.set_ylabel("price", fontsize=8)
        ax.tick_params(labelsize=7)
        ax.grid(alpha=0.25)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        return buf.getvalue()
    finally:
        plt.close(fig)
