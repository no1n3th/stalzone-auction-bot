"""Circuit breaker: CLOSED -> OPEN -> HALF_OPEN state machine (no external deps)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from enum import IntEnum
from typing import TypeVar

import structlog

logger = structlog.get_logger("stalzone.circuit")

T = TypeVar("T")


class CircuitState(IntEnum):
    CLOSED = 0
    HALF_OPEN = 1
    OPEN = 2


class CircuitOpenError(RuntimeError):
    """Raised when the circuit is open and calls are rejected."""


class _Probe:
    def __init__(self) -> None:
        self.verdict: str | None = None


class CircuitBreaker:
    """
    failure_threshold failures across min_distinct_keys within window_sec -> OPEN.
    After recovery_timeout -> HALF_OPEN (up to half_open_max_calls probes).
    half_open_max_calls successes -> CLOSED; any failure -> OPEN again.
    """

    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,
        window_sec: float = 60.0,
        recovery_timeout: float = 30.0,
        half_open_max_calls: int = 3,
        on_state_change: Callable[[CircuitState], None] | None = None,
        min_distinct_keys: int = 1,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.window_sec = window_sec
        self.recovery_timeout = recovery_timeout
        self.half_open_max_calls = half_open_max_calls
        self.min_distinct_keys = max(1, int(min_distinct_keys))
        self._on_state_change = on_state_change
        self._state = CircuitState.CLOSED
        self._failures: deque[tuple[float, str | None]] = deque()
        self._opened_at: float = 0.0
        self._half_open_in_flight = 0
        self._half_open_successes = 0
        self._half_open_since: float = 0.0
        self._lock = asyncio.Lock()

    @property
    def state(self) -> CircuitState:
        return self._state

    async def call(self, coro_factory: Callable[[], Awaitable[T]], key: str | None = None) -> T:
        async with self._lock:
            self._maybe_transition_locked()
            if self._state == CircuitState.OPEN:
                raise CircuitOpenError(f"Circuit '{self.name}' is OPEN")
            if self._state == CircuitState.HALF_OPEN:
                if self._half_open_in_flight >= self.half_open_max_calls:
                    raise CircuitOpenError(f"Circuit '{self.name}' is HALF_OPEN and busy")
                self._half_open_in_flight += 1
        try:
            result = await coro_factory()
        except asyncio.CancelledError:
            async with self._lock:
                if self._state == CircuitState.HALF_OPEN:
                    self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
            raise
        except Exception:
            await self._on_failure(key)
            raise
        await self._on_success()
        return result

    async def reset(self) -> None:
        async with self._lock:
            self._state = CircuitState.CLOSED
            self._failures.clear()
            self._half_open_in_flight = 0
            self._half_open_successes = 0

    def _maybe_transition_locked(self) -> None:
        if (
            self._state == CircuitState.OPEN
            and (time.monotonic() - self._opened_at) >= self.recovery_timeout
        ):
            self._state = CircuitState.HALF_OPEN
            self._half_open_in_flight = 0
            self._half_open_successes = 0
            self._notify()

    def _record_failure_sync(self, now: float, key: str | None) -> bool:
        self._failures.append((now, key))
        cutoff = now - self.window_sec
        while self._failures and self._failures[0][0] < cutoff:
            self._failures.popleft()
        distinct_keys = {k for _, k in self._failures}
        return (
            len(self._failures) >= self.failure_threshold
            and len(distinct_keys) >= self.min_distinct_keys
        )

    async def _on_failure(self, key: str | None = None) -> None:
        async with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                self._state = CircuitState.OPEN
                self._opened_at = time.monotonic()
                self._notify()
                return
            now = time.monotonic()
            if self._record_failure_sync(now, key) and self._state != CircuitState.OPEN:
                self._state = CircuitState.OPEN
                self._opened_at = now
                self._notify()

    async def _on_success(self) -> None:
        async with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
                self._half_open_successes += 1
                if self._half_open_successes >= self.half_open_max_calls:
                    self._state = CircuitState.CLOSED
                    self._failures.clear()
                    self._notify()

    def _notify(self) -> None:
        logger.info("Circuit state changed", circuit=self.name, state=self._state.name)
        if self._on_state_change is not None:
            with contextlib.suppress(Exception):
                self._on_state_change(self._state)

    def allow(self) -> bool:
        now = time.monotonic()
        if self._state == CircuitState.CLOSED:
            return True
        if self._state == CircuitState.OPEN:
            if (now - self._opened_at) < self.recovery_timeout:
                return False
            self._state = CircuitState.HALF_OPEN
            self._half_open_in_flight = 0
            self._half_open_successes = 0
            self._half_open_since = now
            self._notify()
        if (
            self._state == CircuitState.HALF_OPEN
            and self._half_open_since > 0.0
            and (now - self._half_open_since) > self.recovery_timeout
        ):
            self._half_open_in_flight = 0
            self._half_open_since = now
        if self._half_open_in_flight >= max(1, self.half_open_max_calls):
            return False
        self._half_open_in_flight += 1
        return True

    @contextmanager
    def probe(self, key: str | None = None) -> Iterator[_Probe]:
        """Acquire one half-open permit and guarantee release on any exit."""
        if not self.allow():
            raise CircuitOpenError(f"Circuit '{self.name}' is OPEN")
        pr = _Probe()
        try:
            yield pr
        except (asyncio.CancelledError, KeyboardInterrupt):
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
            raise
        except Exception:
            if pr.verdict == "failure":
                self.on_failure(key)
            elif self._state == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
            raise
        else:
            if pr.verdict == "success":
                self.on_success()
            elif pr.verdict == "failure":
                self.on_failure(key)
            elif self._state == CircuitState.HALF_OPEN:
                self._half_open_in_flight = max(0, self._half_open_in_flight - 1)

    def on_success(self) -> None:
        if self._state == CircuitState.HALF_OPEN:
            self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
            self._half_open_successes += 1
            if self._half_open_successes >= max(1, self.half_open_max_calls):
                self._state = CircuitState.CLOSED
                self._failures.clear()
                self._notify()
        elif self._state != CircuitState.CLOSED:
            self._state = CircuitState.CLOSED
            self._failures.clear()
            self._notify()

    def on_failure(self, key: str | None = None) -> None:
        now = time.monotonic()
        if self._state == CircuitState.HALF_OPEN:
            self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
            self._state = CircuitState.OPEN
            self._opened_at = now
            self._notify()
            return
        if self._record_failure_sync(now, key) and self._state != CircuitState.OPEN:
            self._state = CircuitState.OPEN
            self._opened_at = now
            self._notify()
