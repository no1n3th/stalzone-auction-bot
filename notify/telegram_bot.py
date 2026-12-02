"""Telegram notifier + bot (aiogram 3.x): second equal-priority channel.

Graceful degradation: when ``telegram_bot_token`` is empty neither the
notifier nor the dispatcher start, and the app keeps running with Discord only.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from html import escape
from typing import Any

import structlog

from config.settings import Settings
from notify.base import BaseNotifier

log = structlog.get_logger(__name__)

DLQFactory = Callable[[dict[str, Any]], Awaitable[None]]

TG_MESSAGE_LIMIT = 4096
TG_CAPTION_LIMIT = 1024


class _SlidingWindowThrottle:
    """Global ~N messages/sec throttle across all chats."""

    def __init__(self, rate_per_sec: float) -> None:
        self.rate = max(0.1, rate_per_sec)
        self._timestamps: list[float] = []
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                self._timestamps = [t for t in self._timestamps if now - t < 1.0]
                if len(self._timestamps) < self.rate:
                    self._timestamps.append(now)
                    return
                wait = 1.0 - (now - self._timestamps[0])
            await asyncio.sleep(max(wait, 0.01))


def render_event_html(renderable: Any) -> str:
    """Render a queued payload (event embed dict or plain text) to HTML."""
    if isinstance(renderable, str):
        return renderable[:TG_MESSAGE_LIMIT]
    if not isinstance(renderable, dict):
        return str(renderable)[:TG_MESSAGE_LIMIT]
    title = str(renderable.get("title", "Событие"))
    lines = [f"<b>{escape(title)}</b>"]
    description = renderable.get("description")
    if description:
        lines.append(escape(str(description)))
    fields = renderable.get("fields") or []
    parts: list[str] = []
    for field in fields:
        name = escape(str(field.get("name", "")))
        value = escape(str(field.get("value", "")))
        parts.append(f"{name}: <code>{value}</code>")
    if parts:
        lines.append(" | ".join(parts))
    text = "\n".join(lines)
    return text[:TG_MESSAGE_LIMIT]


class TelegramNotifier(BaseNotifier):
    """Queued HTML notifications to static chat ids + DB subscribers."""

    channel = "telegram"

    def __init__(
        self,
        settings: Settings,
        bot: Any = None,
        dlq_factory: DLQFactory | None = None,
        subscribers_provider: Callable[[], Awaitable[list[int]]] | None = None,
    ) -> None:
        self.settings = settings
        self.bot = bot
        self.dlq_factory = dlq_factory
        self.subscribers_provider = subscribers_provider
        #: in-memory TTL cache for DB subscriber chat ids (avoids a SELECT
        #: per notification batch); invalidated via invalidate_subscribers().
        self._subs_cache: list[int] | None = None
        self._subs_cache_ts: float = 0.0
        self._subs_ttl_sec: float = 45.0
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=settings.notify_queue_size
        )
        self.throttle = _SlidingWindowThrottle(settings.telegram_rate_per_sec)
        self._sent = 0
        self._failed = 0

    def invalidate_subscribers(self) -> None:
        """Drop the cached subscriber list (call after /subscribe changes)."""
        self._subs_cache = None
        self._subs_cache_ts = 0.0

    # ---------- recipients ----------
    async def targets(self) -> list[int]:
        chats: set[int] = set(self.settings.telegram_chat_id_list)
        if self.subscribers_provider is not None:
            now = time.monotonic()
            if self._subs_cache is None or now - self._subs_cache_ts > self._subs_ttl_sec:
                try:
                    self._subs_cache = await self.subscribers_provider()
                    self._subs_cache_ts = now
                except Exception as exc:
                    log.warning("telegram_subscribers_fetch_failed", error=str(exc))
            if self._subs_cache is not None:
                chats.update(self._subs_cache)
        return sorted(chats)

    def render_event(self, event: Any, item_name: str = "") -> str:
        """BaseNotifier hook: Telegram renders events as HTML text with emoji."""
        try:
            from notify.discord import EVENT_STYLE

            style = EVENT_STYLE.get(event.event_type, {"emoji": "\U0001F514"})
            emoji = str(style.get("emoji", "\U0001F514"))
        except Exception:
            emoji = "\U0001F514"
        lines = [f"{emoji} <b>{escape(str(event.title))}</b>"]
        subject = item_name or str(event.item_id)
        if subject:
            lines.append(escape(subject))
        parts = [
            f"{escape(str(k))}: <code>{escape(str(v))}</code>"
            for k, v in event.fields.items()
            if k != "items"
        ]
        if parts:
            lines.append(" | ".join(parts))
        return "\n".join(lines)[:TG_MESSAGE_LIMIT]

    # ---------- queue ----------
    async def enqueue(
        self,
        key: str,
        renderable: Any,
        detected_at: datetime,
        chart_png: bytes | None = None,
    ) -> None:
        try:
            self.queue.put_nowait(
                {
                    "key": key,
                    "renderable": renderable,
                    "detected_at": detected_at.isoformat(),
                    "chart_png": chart_png,
                }
            )
        except asyncio.QueueFull:
            log.warning("telegram_queue_full_drop", key=key)

    # ---------- sending ----------
    async def _send_one(self, payload: dict[str, Any]) -> bool:
        if self.bot is None:
            log.info("telegram_no_bot_skip")
            return True
        text = render_event_html(payload["renderable"])
        chart_png = payload.get("chart_png")
        photo: Any = None
        if chart_png:
            from aiogram.types import BufferedInputFile

            photo = BufferedInputFile(bytes(chart_png), filename="chart.png")
        ok = True
        for chat_id in await self.targets():
            attempts_left = 3  # initial + retries on transient flood errors
            while True:
                await self.throttle.acquire()
                try:
                    if photo is not None:
                        caption = text[:TG_CAPTION_LIMIT]
                        await self.bot.send_photo(chat_id, photo=photo, caption=caption)
                    else:
                        await self.bot.send_message(
                            chat_id, text, link_preview_options=None
                        )
                    self._sent += 1
                    break
                except Exception as exc:  # aiogram raises many error types
                    attempts_left -= 1
                    message = str(exc)
                    retryable = "retry after" in message or "Too Many Requests" in message
                    if retryable and attempts_left > 0:
                        delay = 1.0
                        for token in message.split():
                            if token.isdigit():
                                delay = min(float(token), 30.0)
                                break
                        log.warning("telegram_flood_wait", chat_id=chat_id, delay=delay)
                        await asyncio.sleep(delay)
                        continue
                    log.error("telegram_send_failed", chat_id=chat_id, error=message)
                    ok = False
                    break
        return ok

    async def run_sender(self, stop: asyncio.Event) -> None:
        """Batch sender loop; drains the queue on shutdown."""
        while not stop.is_set() or not self.queue.empty():
            batch: list[dict[str, Any]] = []
            try:
                first = await asyncio.wait_for(self.queue.get(), timeout=1.0)
                batch.append(first)
                while len(batch) < self.settings.notify_batch_size:
                    batch.append(self.queue.get_nowait())
            except (TimeoutError, asyncio.QueueEmpty):
                pass
            for payload in batch:
                if not await self._send_one(payload):
                    self._failed += 1
                    if self.dlq_factory is not None:
                        try:
                            entry = {k: v for k, v in payload.items() if k != "chart_png"}
                            entry["channel"] = self.channel
                            await self.dlq_factory(entry)
                        except Exception as exc:
                            log.error("telegram_dlq_push_failed", error=str(exc))
                await asyncio.sleep(self.settings.notify_send_interval_sec / 10.0)

    async def replay_dlq(self, payloads: list[dict[str, Any]]) -> tuple[int, int]:
        """Returns (sent, failed)."""
        sent = failed = 0
        for payload in payloads:
            if await self._send_one(payload):
                sent += 1
            else:
                failed += 1
        return sent, failed


# ---------- bot commands ----------

_START_HELP = (
    "<b>Stalzone Auction Bot</b>\n\n"
    "Команды:\n"
    "/status — аптайм и метрики сканера\n"
    "/items — отслеживаемые предметы\n"
    "/last [N] — последние N уведомлений (по умолчанию 5, макс 20)\n"
    "/subscribe &lt;секрет&gt; — подписать этот чат на рассылку\n"
    "/help — эта справка"
)


def build_dispatcher(
    settings: Settings,
    container_ref: Any,
) -> Any:
    """Create an aiogram Router with the bot command handlers.

    ``container_ref`` gives access to db/metrics/notifiers/artifacts lazily so
    the router can be built before the container finishes wiring.
    """
    from aiogram import Dispatcher
    from aiogram.filters import Command, CommandObject
    from aiogram.types import Message

    dp = Dispatcher()

    def _uptime() -> str:
        started = getattr(container_ref, "started_at", time.time())
        secs = int(time.time() - started)
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        return f"{h}ч {m}м {s}с"

    @dp.message(Command("start", "help"))
    async def cmd_start(message: Message) -> None:
        await message.answer(_START_HELP)

    @dp.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        metrics = getattr(container_ref, "metrics", None)

        def mget(name: str) -> float:
            return metrics.get(name) if metrics is not None else 0.0

        queues = []
        for notifier in getattr(container_ref, "notifiers", []) or []:
            queues.append(f"{notifier.channel}: {notifier.queue_size}")
        lines = [
            "🤖 <b>Статус</b>",
            f"Uptime: {_uptime()}",
            f"Лотов получено: {int(mget('lots_fetched'))}",
            f"Профитных лотов: {int(mget('lots_profitable'))}",
            f"Мета-событий: {int(mget('meta_events'))}",
            f"Сезонных событий: {int(mget('seasonal_events'))}",
            f"Ошибки авторизации API: {int(mget('auth_errors'))}",
            f"Очереди нотификаторов: {', '.join(queues) or 'нет активных каналов'}",
        ]
        await message.answer("\n".join(lines))

    @dp.message(Command("items"))
    async def cmd_items(message: Message) -> None:
        registry = getattr(container_ref, "artifacts", None)
        names = getattr(container_ref, "item_names", {}) or {}
        if registry is None:
            await message.answer("Реестр предметов ещё не готов.")
            return
        arts = registry.all()
        head = f"Отслеживается предметов: <b>{len(arts)}</b>\n"
        body_lines = []
        for art in arts[:80]:
            display = names.get(art.item_id, art.name)
            body_lines.append(f"• <code>{escape(art.item_id)}</code> — {escape(display)}")
        text = head + "\n".join(body_lines)
        await message.answer(text[:TG_MESSAGE_LIMIT])

    @dp.message(Command("last"))
    async def cmd_last(message: Message, command: CommandObject) -> None:
        limit = 5
        if command and command.args:
            with contextlib.suppress(ValueError):
                limit = max(1, min(int(command.args.split()[0]), 20))
        db = getattr(container_ref, "db", None)
        if db is None:
            await message.answer("БД недоступна.")
            return
        from database.repositories.misc import NotificationsRepository

        async with db.session() as session:
            rows = await NotificationsRepository(session).recent(limit=limit)
        if not rows:
            await message.answer("Пока пусто — уведомлений ещё не было.")
            return
        lines = ["🕒 <b>Последние уведомления</b>"]
        for row in rows:
            ts = row.created_at.astimezone(UTC).strftime("%d.%m %H:%M") if row.created_at else "?"
            lines.append(
                f"<code>{ts}</code> [{escape(row.event_type)}] {escape(row.item_id)}"
            )
        await message.answer("\n".join(lines)[:TG_MESSAGE_LIMIT])

    @dp.message(Command("subscribe"))
    async def cmd_subscribe(message: Message, command: CommandObject) -> None:
        secret = (command.args or "").strip() if command else ""
        expected = settings.telegram_subscribe_secret
        if not expected or secret != expected:
            await message.answer("Неверная секретная фраза. Доступны только администраторы.")
            return
        db = getattr(container_ref, "db", None)
        if db is None:
            await message.answer("БД недоступна.")
            return
        from database.repositories.telegram import TelegramSubscriberRepository

        chat = message.chat
        async with db.session() as session:
            await TelegramSubscriberRepository(session).add(
                chat_id=chat.id, username=chat.username or ""
            )
        # drop the notifier's TTL cache so the new subscriber gets events now
        for notifier in getattr(container_ref, "notifiers", []):
            invalidate = getattr(notifier, "invalidate_subscribers", None)
            if callable(invalidate):
                invalidate()
        await message.answer("✅ Подписка оформлена! Этот чат добавлен в рассылку.")

    return dp


class TelegramBot:
    """Wrapper running the aiogram Dispatcher as a background asyncio task."""

    def __init__(self, settings: Settings, container_ref: Any) -> None:
        self.settings = settings
        self.container_ref = container_ref
        self._task: asyncio.Task[None] | None = None
        self._bot: Any = None

    @property
    def bot(self) -> Any:
        return self._bot

    def start(self) -> None:
        if not self.settings.telegram_bot_token:
            log.info("telegram_bot_disabled_no_token")
            return
        self._task = asyncio.create_task(
            self._run(), name="telegram_bot"
        )

    async def _run(self) -> None:
        from aiogram import Bot
        from aiogram.client.default import DefaultBotProperties

        stop: asyncio.Event = self.container_ref.stop_event
        try:
            self._bot = Bot(
                token=self.settings.telegram_bot_token,
                default=DefaultBotProperties(
                    parse_mode="HTML",
                    link_preview_is_disabled=True,
                ),
            )
        except Exception as exc:  # invalid token format must not kill the app
            log.error("telegram_bot_init_failed", error=str(exc))
            return
        try:
            await self._poll_until_stopped(stop)
        except Exception as exc:
            # Isolated failure: a dead/invalid token or unreachable Telegram
            # API stops only the bot task, never AppContainer/scanner/Discord.
            log.error("telegram_bot_fatal", error=str(exc), error_type=type(exc).__name__)
        finally:
            if self._bot is not None:
                with contextlib.suppress(Exception):
                    await self._bot.session.close()
            self._bot = None
            log.info("telegram_bot_stopped")

    async def _poll_until_stopped(self, stop: asyncio.Event) -> None:
        dispatcher = build_dispatcher(self.settings, self.container_ref)
        watcher = asyncio.create_task(stop.wait(), name="telegram_stop_watch")
        polling = asyncio.create_task(
            dispatcher.start_polling(self._bot, allowed_updates=["message"], handle_signals=False),
            name="telegram_polling",
        )
        try:
            done, pending = await asyncio.wait(
                {watcher, polling}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            for task in done:
                exc = task.exception()
                if exc is not None and task is polling:
                    raise exc
        finally:
            watcher.cancel()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
