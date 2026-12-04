"""Rotating pool of DPI-bypass proxy strategies (byedpi/ciadpi SOCKS5 ports).

Split routing: Stalzone API traffic always goes direct; Discord/Telegram
notifications may go through a pool of local ``byedpi`` instances, each one
started with a different anti-DPI strategy (alt1..alt5). The rotator keeps a
sticky active strategy and switches to the next one only on network errors.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterable
from typing import Any

import structlog

from utils.logging_config import mask_url_credentials

log = structlog.get_logger(__name__)


def parse_proxy_list(raw: str | Iterable[str]) -> list[str]:
    """Parse a comma-separated proxy URL string into a clean list."""
    if isinstance(raw, str):
        return [p.strip() for p in raw.split(",") if p.strip()]
    return [str(p).strip() for p in raw if str(p).strip()]


class ProxyRotator:
    """Cyclic, thread-safe rotator over a list of proxy strategies.

    With an empty list it works in "direct" mode: ``current_proxy`` is
    ``None`` and :meth:`rotate` is a no-op returning ``None``.
    """

    def __init__(self, proxies: list[str] | str, channel: str = "", metrics: Any = None) -> None:
        self.proxies: list[str] = parse_proxy_list(proxies)
        self.channel: str = channel
        self.metrics: Any = metrics
        self.current_index: int = 0
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        """Whether any proxy strategy is configured."""
        return bool(self.proxies)

    @property
    def current_proxy(self) -> str | None:
        """Active proxy URL or ``None`` in direct mode."""
        if not self.proxies:
            return None
        return self.proxies[self.current_index % len(self.proxies)]

    async def rotate(self, reason: str) -> str | None:
        """Switch to the next proxy strategy in the pool (cyclically).

        Logs a ``dpi_bypass_switched`` warning with masked URLs so credentials
        never reach the log output. Returns the new active proxy (or ``None``).
        """
        if not self.proxies:
            return None
        async with self._lock:
            old_idx = self.current_index
            self.current_index = (self.current_index + 1) % len(self.proxies)
            old_masked = mask_url_credentials(self.proxies[old_idx])
            new_masked = mask_url_credentials(self.proxies[self.current_index])
        if self.metrics is not None and hasattr(self.metrics, "inc"):
            with contextlib.suppress(Exception):
                self.metrics.inc("dpi_bypass_switches")
                if self.channel:
                    self.metrics.inc(f"dpi_bypass_switches_{self.channel}")
        log.warning(
            "dpi_bypass_switched",
            channel=self.channel,
            old_strategy=old_masked,
            new_strategy=new_masked,
            index=self.current_index,
            total=len(self.proxies),
            reason=reason,
        )
        return self.proxies[self.current_index]
