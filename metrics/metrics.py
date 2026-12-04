"""Prometheus metrics facade (degrades to no-op without prometheus-client)."""

from __future__ import annotations

from typing import Any

try:
    from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

    _HAVE_PROM = True
except ImportError:  # pragma: no cover
    _HAVE_PROM = False


_METRICS = [
    "lots_fetched",
    "lots_fetch_failed",
    "lots_profitable",
    "mid_level_hits",
    "scheduler_deferred",
    "meta_events",
    "seasonal_events",
    "history_rows",
    "auth_errors",
    "notifications_sent",
    "notifications_failed",
]


class MetricsCollector:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and _HAVE_PROM
        self._local: dict[str, float] = {name: 0.0 for name in _METRICS}
        if self.enabled:
            self.registry = CollectorRegistry()
            self._counters = {
                name: Counter(f"stalzone_{name}", f"stalzone {name}", registry=self.registry)
                for name in _METRICS
            }
            self._gauges: dict[str, Any] = {}
            self._histograms: dict[str, Any] = {}

    def inc(self, name: str, value: float = 1.0) -> None:
        self._local[name] = self._local.get(name, 0.0) + value
        if self.enabled:
            if name not in self._counters:
                self._counters[name] = Counter(
                    f"stalzone_{name}", f"stalzone {name}", registry=self.registry
                )
            self._counters[name].inc(value)

    def set_gauge(self, name: str, value: float) -> None:
        self._local[name] = value
        if self.enabled:
            if name not in self._gauges:
                self._gauges[name] = Gauge(
                    f"stalzone_{name}", f"stalzone {name}", registry=self.registry
                )
            self._gauges[name].set(value)

    def observe(self, name: str, value: float) -> None:
        self._local[name] = value
        if self.enabled:
            if name not in self._histograms:
                self._histograms[name] = Histogram(
                    f"stalzone_{name}", f"stalzone {name}", registry=self.registry
                )
            self._histograms[name].observe(value)

    def get(self, name: str) -> float:
        return self._local.get(name, 0.0)

    def render(self) -> bytes:
        if not self.enabled:
            return b"# metrics disabled\n"
        return generate_latest(self.registry)
