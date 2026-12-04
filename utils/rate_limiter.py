"""Async token bucket rate limiter for the Stalcraft API."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping


class TokenBucket:
    """
    Token bucket: capacity=400, refill_rate=400/60 by default.
    acquire() waits when empty (never skips). Server hints from
    x-ratelimit-remaining / x-ratelimit-reset (unix ms) are honored.
    """

    def __init__(self, capacity: int = 400, refill_rate: float = 400.0 / 60.0) -> None:
        self.capacity = capacity
        self.base_refill_rate = refill_rate
        self.refill_rate = refill_rate
        self._base_capacity = float(capacity)
        self._tokens = float(capacity)
        self._updated = time.monotonic()
        self._reset_at: float | None = None  # monotonic ts of server budget reset
        self._last_remaining_ts: float = 0.0  # staleness guard for header hints
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        if self._reset_at is not None and now >= self._reset_at:
            self._tokens = float(self.capacity)
            self.refill_rate = self.base_refill_rate
            self._reset_at = None
            self._updated = now
        elapsed = now - self._updated
        if elapsed > 0:
            self._tokens = min(float(self.capacity), self._tokens + elapsed * self.refill_rate)
            self._updated = now

    def has_headroom(self, reserve: float = 20.0) -> bool:
        self._refill()
        return self._tokens > reserve

    async def acquire(self, tokens: float = 1.0) -> None:
        """Wait until `tokens` are available and consume them."""
        while True:
            async with self._lock:
                self._refill()
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                deficit = tokens - self._tokens
                wait = deficit / self.refill_rate if self.refill_rate > 0 else 1.0
                if self._reset_at is not None:
                    wait = max(wait, self._reset_at - time.monotonic())
            await asyncio.sleep(min(max(wait, 0.01), 5.0))

    async def update_from_headers(self, headers: Mapping[str, str]) -> None:
        """Adapt local pacing to server-side rate-limit headers.

        ``x-ratelimit-remaining`` is a *live* budget snapshot: tokens are
        clamped to it only while the hint is fresh (< window length), so old
        responses can never underfeed the bucket. When most of the quota is
        left the bucket accelerates smoothly up to 2x the base refill rate;
        when the remaining budget drops below ~15% of capacity it throttles
        down toward the server reset window instead of hitting HTTP 429.
        """
        remaining = headers.get("x-ratelimit-remaining")
        reset = headers.get("x-ratelimit-reset")
        async with self._lock:
            now = time.monotonic()
            try:
                if remaining is not None:
                    rem = max(0.0, min(float(int(remaining)), self._base_capacity))
                    # Fresh hints clamp the token count; stale ones are ignored.
                    if self._last_remaining_ts == 0.0 or (
                        now - self._last_remaining_ts
                        < self._base_capacity / max(self.base_refill_rate, 0.001)
                    ):
                        self._tokens = min(self._tokens, rem)
                    else:
                        self._tokens = max(self._tokens, rem)
                    self._last_remaining_ts = now
                    self._updated = now
                    ratio = rem / max(self._base_capacity, 1.0)
                    if ratio >= 0.5:
                        target = self.base_refill_rate * 2.0
                    elif ratio <= 0.15:
                        target = self.base_refill_rate * 0.5
                    else:
                        target = self.base_refill_rate
                    # smooth exponential approach, never a hard jump, capped at 2x base
                    self.refill_rate = min(
                        self.refill_rate + (target - self.refill_rate) * 0.3,
                        self.base_refill_rate * 2.0,
                    )
            except (TypeError, ValueError):
                pass
            try:
                if reset:
                    reset_sec = int(reset) / 1000.0
                    delta = reset_sec - time.time()
                    max_win = (self._base_capacity / max(self.base_refill_rate, 0.001)) * 2.0
                    if 0.0 < delta <= max(120.0, max_win):
                        self._reset_at = time.monotonic() + delta
            except (TypeError, ValueError):
                pass

    async def try_acquire(self, tokens: float = 1.0) -> bool:
        """Non-blocking acquire: consume tokens if available, else return False."""
        async with self._lock:
            self._refill()
            if self._tokens >= tokens:
                self._tokens -= tokens
                return True
            return False

    @property
    def available(self) -> float:
        self._refill()
        return self._tokens
