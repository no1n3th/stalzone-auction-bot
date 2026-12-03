"""Stalzone Bot entry point (Windows-compatible: signal handlers have a fallback)."""

from __future__ import annotations

import asyncio
import contextlib
import signal
import sys

from config.settings import get_settings
from utils.container import AppContainer
from utils.logging_config import configure_logging


async def _run() -> None:
    settings = get_settings()
    configure_logging(settings, level=settings.log_level)
    container = AppContainer(settings)
    try:
        await container.start()

        stop = asyncio.Event()

        def _sig(*_args) -> None:  # type: ignore[no-untyped-def]
            stop.set()

        if sys.platform != "win32":
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, _sig)
        else:
            signal.signal(signal.SIGINT, lambda *_: _sig())
            signal.signal(signal.SIGTERM, lambda *_: _sig())

        with contextlib.suppress(KeyboardInterrupt):
            await stop.wait()
    finally:
        await container.stop()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_run())


if __name__ == "__main__":
    main()
