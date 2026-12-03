"""Telegram notifier + bot (aiogram 3.x): second equal-priority channel.

Graceful degradation: when ``telegram_bot_token`` is empty neither the
notifier nor the dispatcher start, and the app keeps running with Discord only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from html import escape
from typing import Any

import structlog

from config.settings import Settings
from notify.base import BaseNotifier
from notify.proxy_pool import ProxyRotator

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
    """Render a queued payload (card dict / event embed dict / text) to HTML.

    Lot cards (``"card": true`` — the compact Discord-embed structure built by
    ``DiscordNotifier.build_embed``) render with the same layout as the
    Discord reference: bold title, one field per line (markdown-stripped) and
    the single-line footer. Other dicts keep the generic rendering.
    """
    if isinstance(renderable, str):
        text = renderable
        # A card payload may arrive as the JSON string produced by
        # TelegramNotifier.render_event — parse it back so the compact
        # card layout is used instead of raw-text rendering.
        stripped = text.strip()
        if stripped.startswith("{") and '"card"' in stripped:
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                renderable = parsed
            else:
                return text[:TG_MESSAGE_LIMIT]
        else:
            return text[:TG_MESSAGE_LIMIT]
    if not isinstance(renderable, dict):
        return str(renderable)[:TG_MESSAGE_LIMIT]
    title = str(renderable.get("title", "Событие"))
    lines = [f"<b>{escape(title)}</b>"]
    if renderable.get("card"):
        for field in renderable.get("fields") or []:
            name = escape(str(field.get("name", "")))
            value = _strip_md(str(field.get("value", "")))
            lines.append(f"{name}: {escape(value)}")
        footer_text = _footer_text(renderable)
        if footer_text:
            lines.append(f"<i>{escape(footer_text)}</i>")
        return "\n".join(lines)[:TG_MESSAGE_LIMIT]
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
    footer_text = _footer_text(renderable)
    if footer_text:
        lines.append(f"<i>{escape(footer_text)}</i>")
    text = "\n".join(lines)
    return text[:TG_MESSAGE_LIMIT]


def _footer_text(renderable: dict) -> str:
    footer = renderable.get("footer")
    if isinstance(footer, dict):
        return str(footer.get("text", ""))
    return str(footer) if footer else ""


def _strip_md(value: str) -> str:
    """Drop Discord markdown (``**bold**``, `` `code` ``) for the TG card."""
    return value.replace("**", "").replace("`", "")


class TelegramNotifier(BaseNotifier):
    """Queued HTML notifications to static chat ids + DB subscribers."""

    channel = "telegram"

    def __init__(
        self,
        settings: Settings,
        bot: Any = None,
        dlq_factory: DLQFactory | None = None,
        subscribers_provider: Callable[[], Awaitable[list[int]]] | None = None,
        rotator: ProxyRotator | None = None,
        bot_provider: Callable[[], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.bot = bot
        self.bot_provider = bot_provider
        self.dlq_factory = dlq_factory
        self.subscribers_provider = subscribers_provider
        #: proxy-strategy rotator shared with TelegramBot (split routing);
        #: network errors switch to the next byedpi strategy + reconnect.
        self.rotator = rotator or ProxyRotator(
            settings.get_telegram_proxies(), channel="telegram"
        )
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
        #: item_id -> RU name map (wired by the container); empty DB keeps the
        #: safe fallback to raw ids in season notifications.
        self.item_names: dict[str, str] = {}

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
        """BaseNotifier hook: Telegram renders events as concise HTML cards.

        Profitable-lot events carry the canonical card payload in
        ``event.fields["card"]`` (the same structure Discord shows: fixed
        title, ordered fields, single-line footer) — it is forwarded as-is so
        ``render_event_html`` produces the reference layout without emoji
        walls. Other event types get a short title + key/value lines.
        """
        fields = getattr(event, "fields", None) or {}
        card = fields.get("card") if isinstance(fields, dict) else None
        if isinstance(card, dict):
            return json.dumps(card, ensure_ascii=False)[:TG_MESSAGE_LIMIT]
        from notify.discord import (
            EVENT_FIELD_LABELS_RU,
            _HIDDEN_EVENT_FIELDS,
            resolve_item_names,
        )

        lines = [f"<b>{escape(str(event.title))}</b>"]
        subject = item_name or str(getattr(event, "item_id", ""))
        if subject:
            lines.append(escape(subject))
        for key, value in fields.items():
            # human RU labels, technical fields hidden, ids resolved to names
            if key in _HIDDEN_EVENT_FIELDS or value is None:
                continue
            label = EVENT_FIELD_LABELS_RU.get(str(key).strip().lower(), str(key))
            key_l = str(key).strip().lower()
            if isinstance(value, (list, tuple)):
                text = escape(resolve_item_names(list(value), self.item_names))
            elif "pct" in key_l or "процент" in key_l:
                # signed percent without the broken "+-" prefix
                from utils.notify_card import signed_pct

                try:
                    text = escape(signed_pct(float(value)))
                except (TypeError, ValueError):
                    text = escape(str(value))
            elif isinstance(value, float):
                text = f"{value:,.0f}".replace(",", " ")
            else:
                text = escape(str(value))
            lines.append(f"{escape(label)}: <code>{text}</code>")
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
    def _network_errors(self) -> tuple[type[BaseException], ...]:
        """Exception types that indicate a broken proxy/DPI route."""
        errors: list[type[BaseException]] = [TimeoutError, OSError]
        try:
            from aiogram.exceptions import TelegramNetworkError

            errors.append(TelegramNetworkError)
        except ImportError:  # pragma: no cover - aiogram is a hard dep
            pass
        return tuple(errors)

    async def _rotate_proxy(self, reason: str) -> None:
        """Switch DPI-bypass strategy and rebuild the Bot's aiohttp session."""
        await self.rotator.rotate(reason)
        if self.bot is not None:
            with contextlib.suppress(Exception):
                await self.bot.session.close()
            try:
                self.bot.session = build_telegram_session(self.settings, self.rotator)
            except Exception as exc:
                log.error("telegram_session_rebuild_failed", error=str(exc))

    async def _send_one(self, payload: dict[str, Any]) -> bool:
        if self.bot is None and self.bot_provider is not None:
            self.bot = self.bot_provider()
        if self.bot is None:
            log.info("telegram_no_bot_skip")
            return True
        renderable = payload["renderable"]
        text = render_event_html(renderable)
        chart_png = payload.get("chart_png")
        photo: Any = None
        photo_url: str | None = None
        if chart_png:
            from aiogram.types import BufferedInputFile

            photo = BufferedInputFile(bytes(chart_png), filename="chart.png")
        else:
            # no chart attached: send the item icon (EXBO URL) as the photo
            # so every card stays visual; fall back to plain text on failure.
            icon_url = ""
            if isinstance(renderable, dict):
                icon_url = str(renderable.get("icon_url") or "")
            elif isinstance(renderable, str):
                with contextlib.suppress(Exception):
                    parsed = json.loads(renderable)
                    if isinstance(parsed, dict):
                        icon_url = str(parsed.get("icon_url") or "")
            if icon_url.startswith("http"):
                photo_url = icon_url
        ok = True
        network_errors = self._network_errors()
        for chat_id in await self.targets():
            attempts_left = 3  # initial + retries on transient flood errors
            net_attempts = max(1, len(self.rotator.proxies)) if self.rotator.enabled else 1
            while True:
                await self.throttle.acquire()
                try:
                    if photo is not None:
                        caption = text[:TG_CAPTION_LIMIT]
                        try:
                            await self.bot.send_photo(chat_id, photo=photo, caption=caption)
                        except network_errors:
                            raise
                        except Exception as exc:
                            log.warning("telegram_chart_photo_failed", chat_id=chat_id, error=str(exc))
                            await self.bot.send_message(chat_id, text, link_preview_options=None)
                    elif photo_url is not None:
                        caption = text[:TG_CAPTION_LIMIT]
                        try:
                            await self.bot.send_photo(
                                chat_id, photo=photo_url, caption=caption
                            )
                        except network_errors:
                            raise  # route problem: rotate proxy & retry below
                        except Exception as exc:
                            # Telegram failed to fetch the remote icon (live
                            # bug: sendPhoto with an external raw.githubusercontent
                            # URL was rejected by TG servers and the whole
                            # notification was lost): degrade IMMEDIATELY to a
                            # plain sendMessage so delivery stays 100 %.
                            log.warning(
                                "telegram_icon_photo_failed",
                                chat_id=chat_id,
                                error=str(exc),
                            )
                            try:
                                await self.bot.send_message(
                                    chat_id, text, link_preview_options=None
                                )
                            except network_errors:
                                raise  # route problem: rotate proxy & retry
                            except Exception as fallback_exc:
                                log.error(
                                    "telegram_text_fallback_failed",
                                    chat_id=chat_id,
                                    error=str(fallback_exc),
                                )
                                log.error("telegram_send_failed", chat_id=chat_id)
                                ok = False
                            if ok:
                                self._sent += 1
                            break
                    else:
                        await self.bot.send_message(
                            chat_id, text, link_preview_options=None
                        )
                    self._sent += 1
                    break
                except network_errors as exc:
                    # Network/proxy failure: rotate to the next byedpi strategy
                    # and retry on the fresh connection (never on HTTP-level TG
                    # errors like 4xx, handled below).
                    message = f"{type(exc).__name__}: {exc}"
                    net_attempts -= 1
                    if self.rotator.enabled and net_attempts >= 0:
                        await self._rotate_proxy(message)
                        continue
                    log.error("telegram_send_network_error", chat_id=chat_id, error=message)
                    ok = False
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
            f"Профитных лотов: {int(mget('lots_profitable') + mget('mid_level_hits'))}",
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


def build_telegram_session(settings: Settings, rotator: ProxyRotator) -> Any:
    """Create an aiogram AiohttpSession bound to the active proxy strategy.

    Uses ``AiohttpSession(proxy=...)`` from aiohttp-socks when a proxy pool is
    configured; optionally points the Bot API at a reverse-proxy base URL
    (``telegram_api_base_url``). Returns ``None`` when aiogram is unavailable.
    """
    from aiogram.client.session.aiohttp import AiohttpSession

    kwargs: dict[str, Any] = {}
    api_base = settings.telegram_api_base_url.strip()
    if api_base:
        from aiogram.client.telegram import TelegramAPIServer

        kwargs["api"] = TelegramAPIServer.from_base(api_base, is_local=True)
    proxy = rotator.current_proxy
    if proxy:
        kwargs["proxy"] = proxy
    return AiohttpSession(**kwargs)


class TelegramBot:
    """Wrapper running the aiogram Dispatcher as a background asyncio task."""

    def __init__(self, settings: Settings, container_ref: Any) -> None:
        self.settings = settings
        self.container_ref = container_ref
        self._task: asyncio.Task[None] | None = None
        self._bot: Any = None
        self.rotator = ProxyRotator(
            settings.get_telegram_proxies(), channel="telegram"
        )

    @property
    def bot(self) -> Any:
        return self._bot

    def start(self) -> None:
        if not self.settings.telegram_bot_token:
            log.info("telegram_bot_disabled_no_token")
            return
        if self.rotator.enabled:
            from utils.logging_config import mask_url_credentials

            log.info(
                "telegram_proxy_enabled",
                strategies=len(self.rotator.proxies),
                proxy=mask_url_credentials(self.rotator.current_proxy or ""),
            )
        else:
            log.info("telegram_direct_route")
        self._task = asyncio.create_task(
            self._run(), name="telegram_bot"
        )

    def _make_bot(self) -> Any:
        from aiogram import Bot
        from aiogram.client.default import DefaultBotProperties

        session = build_telegram_session(self.settings, self.rotator)
        return Bot(
            token=self.settings.telegram_bot_token,
            session=session,
            default=DefaultBotProperties(
                parse_mode="HTML",
                link_preview_is_disabled=True,
            ),
        )

    async def _close_bot_session(self) -> None:
        if self._bot is not None:
            with contextlib.suppress(Exception):
                await self._bot.session.close()

    async def _run(self) -> None:
        stop: asyncio.Event = self.container_ref.stop_event
        try:
            self._bot = self._make_bot()
        except Exception as exc:  # invalid token format must not kill the app
            log.error("telegram_bot_init_failed", error=str(exc))
            return
        tg_n = next((n for n in getattr(self.container_ref, 'notifiers', []) if isinstance(n, TelegramNotifier)), None)
        if tg_n is not None:
            tg_n.bot = self._bot
            tg_n.rotator = self.rotator
        try:
            await self._poll_until_stopped(stop)
        except Exception as exc:
            # Isolated failure: a dead/invalid token or unreachable Telegram
            # API stops only the bot task, never AppContainer/scanner/Discord.
            log.error("telegram_bot_fatal", error=str(exc), error_type=type(exc).__name__)
        finally:
            await self._close_bot_session()
            self._bot = None
            log.info("telegram_bot_stopped")

    def _is_network_error(self, exc: BaseException) -> bool:
        network_errors: tuple[type[BaseException], ...] = (TimeoutError, OSError)
        try:
            from aiogram.exceptions import TelegramNetworkError

            network_errors = (*network_errors, TelegramNetworkError)
        except ImportError:  # pragma: no cover
            pass
        return isinstance(exc, network_errors)

    async def _poll_until_stopped(self, stop: asyncio.Event) -> None:
        dispatcher = build_dispatcher(self.settings, self.container_ref)
        while not stop.is_set():
            watcher = asyncio.create_task(stop.wait(), name="telegram_stop_watch")
            polling = asyncio.create_task(
                dispatcher.start_polling(
                    self._bot, allowed_updates=["message"], handle_signals=False
                ),
                name="telegram_polling",
            )
            network_exc: Exception | None = None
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
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop.is_set() or not self._is_network_error(exc):
                    raise
                network_exc = exc
            finally:
                watcher.cancel()
            if network_exc is None:
                return  # polling stopped cleanly (shutdown)
            # Network drop: rotate the DPI-bypass strategy, reconnect, restart.
            await self.rotator.rotate(f"{type(network_exc).__name__}: {network_exc}")
            await self._close_bot_session()
            try:
                self._bot = self._make_bot()
            except Exception as init_exc:
                log.error("telegram_bot_reinit_failed", error=str(init_exc))
                return
            tg_notifier = next(
                (
                    n
                    for n in getattr(self.container_ref, "notifiers", [])
                    if isinstance(n, TelegramNotifier)
                ),
                None,
            )
            if tg_notifier is not None:
                tg_notifier.bot = self._bot
                tg_notifier.rotator = self.rotator
            log.warning("telegram_polling_restarted", backoff_sec=2.0)
            await asyncio.sleep(2.0)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
