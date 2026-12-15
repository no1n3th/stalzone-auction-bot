"""Telegram notifier + bot (aiogram 3.x): second equal-priority channel.

Graceful degradation: when ``telegram_bot_token`` is empty neither the
notifier nor the dispatcher start, and the app keeps running with Discord only.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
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
from utils.dbsession import read_session, write_session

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


def render_event_html(renderable: Any, limit: int = TG_MESSAGE_LIMIT) -> str:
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
                return text[:limit]
        else:
            return text[:limit]
    if not isinstance(renderable, dict):
        return str(renderable)[:limit]

    def _join_bounded(html_lines: list[str]) -> str:
        out: list[str] = []
        used = 0
        for line in html_lines:
            extra = len(line) + (1 if out else 0)
            if used + extra > limit:
                break
            out.append(line)
            used += extra
        return "\n".join(out)

    title = str(renderable.get("title", "\u0421\u043e\u0431\u044b\u0442\u0438\u0435"))[:200]
    lines = [f"<b>{escape(title)}</b>"]
    if renderable.get("card"):
        for field in renderable.get("fields") or []:
            name = escape(str(field.get("name", ""))[:80])
            value = _strip_md(str(field.get("value", "")))[:300]
            lines.append(f"{name}: {escape(value)}")
        footer_text = _footer_text(renderable)[:200]
        if footer_text:
            lines.append(f"<i>{escape(footer_text)}</i>")
        return _join_bounded(lines)
    description = renderable.get("description")
    if description:
        lines.append(escape(str(description)[:1000]))
    fields = renderable.get("fields") or []
    parts: list[str] = []
    for field in fields:
        name = escape(str(field.get("name", ""))[:80])
        value = escape(str(field.get("value", ""))[:200])
        parts.append(f"{name}: <code>{value}</code>")
    if parts:
        lines.append(" | ".join(parts)[:2000])
    footer_text = _footer_text(renderable)[:200]
    if footer_text:
        lines.append(f"<i>{escape(footer_text)}</i>")
    return _join_bounded(lines)


def _footer_text(renderable: dict[str, Any]) -> str:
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
        db: Any = None,
        metrics: Any = None,
    ) -> None:
        self.settings = settings
        self.bot = bot
        self.bot_provider = bot_provider
        self.dlq_factory = dlq_factory
        self.subscribers_provider = subscribers_provider
        self.db = db
        #: proxy-strategy rotator shared with TelegramBot (split routing);
        #: network errors switch to the next byedpi strategy + reconnect.
        self.rotator = rotator or ProxyRotator(
            settings.get_telegram_proxies(), channel="telegram", metrics=metrics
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
        self.per_chat_interval_sec: float = float(
            getattr(settings, "telegram_per_chat_interval_sec", 1.05)
        )
        self._chat_last_send: dict[int, float] = {}
        self._blocked_chats_until: dict[int, float] = {}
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
            _HIDDEN_EVENT_FIELDS,
            EVENT_FIELD_LABELS_RU,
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
        *,
        skip_dlq: bool = False,
    ) -> None:
        try:
            self.queue.put_nowait(
                {
                    "key": key,
                    "renderable": renderable,
                    "detected_at": detected_at.isoformat(),
                    "chart_png": chart_png,
                    "skip_dlq": skip_dlq,
                }
            )
        except asyncio.QueueFull:
            log.warning("telegram_queue_full_dlq", key=key)
            m = getattr(self, "metrics", None)
            if m is not None and hasattr(m, "inc"):
                m.inc("notify_queue_dropped")
            if not skip_dlq and self.dlq_factory is not None:
                try:
                    await self.dlq_factory(
                        {
                            "channel": self.channel,
                            "key": key,
                            "renderable": renderable,
                            "detected_at": detected_at.isoformat(),
                            "skip_dlq": skip_dlq,
                        }
                    )
                except Exception as exc:
                    log.error("telegram_queue_full_dlq_failed", error=str(exc))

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
            log.warning("telegram_bot_not_ready_retry")
            return False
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
        failed_chats: list[int] = []
        network_errors = self._network_errors()
        raw_targets = payload.get("chat_ids")
        target_chats = (
            [int(cid) for cid in raw_targets]
            if isinstance(raw_targets, list) and raw_targets
            else await self.targets()
        )
        if not target_chats:
            log.warning("telegram_no_targets_retry")
            return False
        for chat_id in target_chats:
            if self._blocked_chats_until.get(chat_id, 0.0) > time.monotonic():
                continue
            attempts_left = 4  # initial + retries on transient flood errors
            net_attempts = max(1, len(self.rotator.proxies)) if self.rotator.enabled else 1
            while True:
                if self.per_chat_interval_sec > 0:
                    gap = self.per_chat_interval_sec - (
                        time.monotonic() - self._chat_last_send.get(chat_id, 0.0)
                    )
                    if gap > 0:
                        await asyncio.sleep(gap)
                await self.throttle.acquire()
                try:
                    if photo is not None:
                        caption = render_event_html(renderable, limit=TG_CAPTION_LIMIT)
                        try:
                            await self.bot.send_photo(chat_id, photo=photo, caption=caption)
                        except network_errors:
                            raise
                        except Exception as exc:
                            log.warning(
                                "telegram_chart_photo_failed", chat_id=chat_id, error=str(exc)
                            )
                            await self.bot.send_message(chat_id, text, link_preview_options=None)
                    elif photo_url is not None:
                        caption = render_event_html(renderable, limit=TG_CAPTION_LIMIT)
                        try:
                            await self.bot.send_photo(chat_id, photo=photo_url, caption=caption)
                        except network_errors:
                            raise  # route problem: rotate proxy & retry below
                        except Exception as exc:
                            from aiogram.exceptions import TelegramRetryAfter

                            if isinstance(exc, TelegramRetryAfter):
                                raise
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
                                from aiogram.exceptions import TelegramRetryAfter

                                if isinstance(fallback_exc, TelegramRetryAfter):
                                    raise
                                log.error(
                                    "telegram_text_fallback_failed",
                                    chat_id=chat_id,
                                    error=str(fallback_exc),
                                )
                                log.error("telegram_send_failed", chat_id=chat_id)
                                ok = False
                                failed_chats.append(chat_id)
                            if chat_id not in failed_chats:
                                self._sent += 1
                            break
                    else:
                        await self.bot.send_message(chat_id, text, link_preview_options=None)
                    self._chat_last_send[chat_id] = time.monotonic()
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
                    failed_chats.append(chat_id)
                    break
                except Exception as exc:  # aiogram raises many error types
                    try:
                        from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
                    except ImportError:  # pragma: no cover
                        TelegramForbiddenError = TelegramRetryAfter = ()  # type: ignore[misc,assignment]
                    if isinstance(exc, TelegramRetryAfter):
                        attempts_left -= 1
                        if attempts_left > 0:
                            delay = min(max(float(exc.retry_after), 0.1), 30.0)
                            log.warning("telegram_flood_wait", chat_id=chat_id, delay=delay)
                            await asyncio.sleep(delay)
                            continue
                    if isinstance(exc, TelegramForbiddenError):
                        await self._prune_blocked_chat(chat_id)
                        log.error("telegram_send_forbidden", chat_id=chat_id)
                        ok = False
                        failed_chats.append(chat_id)
                        break
                    attempts_left -= 1
                    message = str(exc)
                    retry_after_attr = getattr(exc, "retry_after", None)
                    retryable = (
                        retry_after_attr is not None
                        or "retry after" in message.lower()
                        or "too many requests" in message.lower()
                    )
                    if retryable and attempts_left > 0:
                        delay = 1.0
                        if isinstance(retry_after_attr, (int, float)):
                            delay = min(max(float(retry_after_attr), 0.1), 30.0)
                        else:
                            for token in message.split():
                                if token.isdigit():
                                    delay = min(float(token), 30.0)
                                    break
                        log.warning("telegram_flood_wait", chat_id=chat_id, delay=delay)
                        await asyncio.sleep(delay)
                        continue
                    if "forbidden" in message.lower() or "blocked by the user" in message.lower():
                        await self._prune_blocked_chat(chat_id)
                    log.error("telegram_send_failed", chat_id=chat_id, error=message)
                    ok = False
                    failed_chats.append(chat_id)
                    break
        if failed_chats:
            payload["chat_ids"] = failed_chats
        return ok

    async def _prune_blocked_chat(self, chat_id: int) -> None:
        self._blocked_chats_until[chat_id] = time.monotonic() + 3600.0
        if self.subscribers_provider is None:
            return
        try:
            if self.db is not None:
                from database.repositories.telegram import TelegramSubscriberRepository

                async with write_session(self.db) as session:
                    await TelegramSubscriberRepository(session).remove(chat_id)
        except Exception:
            log.warning("telegram_prune_blocked_failed", chat_id=chat_id)
        finally:
            self.invalidate_subscribers()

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
    "\u041a\u043e\u043c\u0430\u043d\u0434\u044b:\n"
    "/status \u2014 \u0430\u043f\u0442\u0430\u0439\u043c \u0438 \u043c\u0435\u0442\u0440\u0438\u043a\u0438 \u0441\u043a\u0430\u043d\u0435\u0440\u0430\n"
    "/items \u2014 \u043e\u0442\u0441\u043b\u0435\u0436\u0438\u0432\u0430\u0435\u043c\u044b\u0435 \u043f\u0440\u0435\u0434\u043c\u0435\u0442\u044b\n"
    "/last [N] \u2014 \u043f\u043e\u0441\u043b\u0435\u0434\u043d\u0438\u0435 N \u0443\u0432\u0435\u0434\u043e\u043c\u043b\u0435\u043d\u0438\u0439 (\u043f\u043e \u0443\u043c\u043e\u043b\u0447\u0430\u043d\u0438\u044e 5, \u043c\u0430\u043a\u0441 20)\n"
    "/subscribe &lt;\u0441\u0435\u043a\u0440\u0435\u0442&gt; \u2014 \u043f\u043e\u0434\u043f\u0438\u0441\u0430\u0442\u044c \u044d\u0442\u043e\u0442 \u0447\u0430\u0442 \u043d\u0430 \u0440\u0430\u0441\u0441\u044b\u043b\u043a\u0443\n"
    "/unsubscribe \u2014 \u043e\u0442\u043f\u0438\u0441\u0430\u0442\u044c\u0441\u044f \u043e\u0442 \u0440\u0430\u0441\u0441\u044b\u043b\u043a\u0438\n"
    "/help \u2014 \u044d\u0442\u0430 \u0441\u043f\u0440\u0430\u0432\u043a\u0430"
)


def build_dispatcher(
    settings: Settings,
    container_ref: Any,
) -> Any:
    """Create an aiogram Router with the bot command handlers."""
    from aiogram import Dispatcher
    from aiogram.filters import Command, CommandObject
    from aiogram.types import Message

    dp = Dispatcher()

    def _uptime() -> str:
        started = getattr(container_ref, "started_at", time.time())
        secs = int(time.time() - started)
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        return f"{h}\u0447 {m}\u043c {s}\u0441"

    async def _is_member(chat_id: int) -> bool:
        allowed = set(getattr(settings, "telegram_chat_id_list", []) or [])
        sub_fn = getattr(container_ref, "_telegram_subscribers", None)
        if callable(sub_fn):
            try:
                allowed.update(await sub_fn())
            except Exception as exc:
                log.warning("telegram_member_check_db_failed", chat_id=chat_id, error=str(exc))
        return chat_id in allowed

    @dp.message(Command("start", "help"))
    async def cmd_start(message: Message) -> None:
        if not await _is_member(message.chat.id):
            return
        await message.answer(_START_HELP)

    @dp.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if not await _is_member(message.chat.id):
            return
        metrics = getattr(container_ref, "metrics", None)

        def mget(name: str) -> float:
            return metrics.get(name) if metrics is not None else 0.0

        def _last_scan_line() -> str:
            from scanner import scheduler as sched_mod

            ts = getattr(sched_mod, "LAST_SUCCESSFUL_SCAN_TS", 0.0) or getattr(
                container_ref, "last_scan_ts", 0.0
            )
            if ts > 0:
                return f"\u041f\u043e\u0441\u043b\u0435\u0434\u043d\u0438\u0439 \u0443\u0441\u043f\u0435\u0448\u043d\u044b\u0439 \u0441\u043a\u0430\u043d: {int(time.time() - ts)} \u0441 \u043d\u0430\u0437\u0430\u0434"
            return "\u041f\u043e\u0441\u043b\u0435\u0434\u043d\u0438\u0439 \u0443\u0441\u043f\u0435\u0448\u043d\u044b\u0439 \u0441\u043a\u0430\u043d: \u0435\u0449\u0451 \u043d\u0435 \u0431\u044b\u043b\u043e"

        queues = [
            f"{n.channel}: {n.queue_size}" for n in (getattr(container_ref, "notifiers", []) or [])
        ]
        lines = [
            "\U0001f916 <b>\u0421\u0442\u0430\u0442\u0443\u0441</b>",
            f"Uptime: {_uptime()}",
            f"\u041b\u043e\u0442\u043e\u0432 \u043f\u043e\u043b\u0443\u0447\u0435\u043d\u043e: {int(mget('lots_fetched'))}",
            f"\u041f\u0440\u043e\u0444\u0438\u0442\u043d\u044b\u0445 \u043b\u043e\u0442\u043e\u0432: {int(mget('lots_profitable') + mget('mid_level_hits'))}",
            f"\u041c\u0435\u0442\u0430-\u0441\u043e\u0431\u044b\u0442\u0438\u0439: {int(mget('meta_events'))}",
            f"\u0421\u0435\u0437\u043e\u043d\u043d\u044b\u0445 \u0441\u043e\u0431\u044b\u0442\u0438\u0439: {int(mget('seasonal_events'))}",
            f"\u041e\u0448\u0438\u0431\u043a\u0438 \u0430\u0432\u0442\u043e\u0440\u0438\u0437\u0430\u0446\u0438\u0438 API: {int(mget('auth_errors'))}",
            f"\u0421\u0431\u043e\u0438 \u0432\u043e\u0440\u043a\u0435\u0440\u043e\u0432: {int(sum(v for k, v in getattr(metrics, '_local', {}).items() if k.startswith('worker_crash_')))}",
            _last_scan_line(),
            f"\u041e\u0447\u0435\u0440\u0435\u0434\u0438 \u043d\u043e\u0442\u0438\u0444\u0438\u043a\u0430\u0442\u043e\u0440\u043e\u0432: {', '.join(queues) or '\u043d\u0435\u0442 \u0430\u043a\u0442\u0438\u0432\u043d\u044b\u0445 \u043a\u0430\u043d\u0430\u043b\u043e\u0432'}",
            f"DLQ (pending/dead): {int(mget('dlq_pending'))}/{int(mget('dlq_dead'))}",
        ]
        await message.answer("\n".join(lines))

    @dp.message(Command("items"))
    async def cmd_items(message: Message) -> None:
        if not await _is_member(message.chat.id):
            return
        registry = getattr(container_ref, "artifacts", None)
        names = getattr(container_ref, "item_names", {}) or {}
        if registry is None:
            await message.answer(
                "\u0420\u0435\u0435\u0441\u0442\u0440 \u043f\u0440\u0435\u0434\u043c\u0435\u0442\u043e\u0432 \u0435\u0449\u0451 \u043d\u0435 \u0433\u043e\u0442\u043e\u0432."
            )
            return
        arts = registry.all()
        head = f"\u041e\u0442\u0441\u043b\u0435\u0436\u0438\u0432\u0430\u0435\u0442\u0441\u044f \u043f\u0440\u0435\u0434\u043c\u0435\u0442\u043e\u0432: <b>{len(arts)}</b>\n"
        out_lines = [head]
        used = len(head)
        for art in arts[:80]:
            display = names.get(art.item_id, art.name)[:100]
            line = f"\u2022 <code>{escape(art.item_id)}</code> \u2014 {escape(display)}"
            if used + len(line) + 1 > TG_MESSAGE_LIMIT:
                break
            out_lines.append(line)
            used += len(line) + 1
        await message.answer("\n".join(out_lines))

    @dp.message(Command("last"))
    async def cmd_last(message: Message, command: CommandObject) -> None:
        db = getattr(container_ref, "db", None)
        if not await _is_member(message.chat.id):
            return
        limit = 5
        if command and command.args:
            with contextlib.suppress(ValueError):
                limit = max(1, min(int(command.args.split()[0]), 20))
        if db is None:
            await message.answer(
                "\u0411\u0414 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u043d\u0430."
            )
            return
        from database.repositories.misc import NotificationsRepository

        async with read_session(db) as session:
            rows = await NotificationsRepository(session).recent(limit=limit)
        if not rows:
            await message.answer(
                "\u041f\u043e\u043a\u0430 \u043f\u0443\u0441\u0442\u043e \u2014 \u0443\u0432\u0435\u0434\u043e\u043c\u043b\u0435\u043d\u0438\u0439 \u0435\u0449\u0451 \u043d\u0435 \u0431\u044b\u043b\u043e."
            )
            return
        lines = [
            "\U0001f552 <b>\u041f\u043e\u0441\u043b\u0435\u0434\u043d\u0438\u0435 \u0443\u0432\u0435\u0434\u043e\u043c\u043b\u0435\u043d\u0438\u044f</b>"
        ]
        used = len(lines[0])
        for row in rows:
            ts = row.created_at.astimezone(UTC).strftime("%d.%m %H:%M") if row.created_at else "?"
            line = f"<code>{ts}</code> [{escape(row.event_type)}] {escape(row.item_id)}"
            if used + len(line) + 1 > TG_MESSAGE_LIMIT:
                break
            lines.append(line)
            used += len(line) + 1
        await message.answer("\n".join(lines))

    @dp.message(Command("subscribe"))
    async def cmd_subscribe(message: Message, command: CommandObject) -> None:
        if getattr(message.chat, "type", "private") != "private":
            await message.answer(
                "\u041f\u043e\u0434\u043f\u0438\u0441\u043a\u0430 \u2014 \u0442\u043e\u043b\u044c\u043a\u043e \u0432 \u043b\u0438\u0447\u043d\u043e\u043c \u0447\u0430\u0442\u0435 \u0441 \u0431\u043e\u0442\u043e\u043c."
            )
            return
        uid = int(getattr(getattr(message, "from_user", None), "id", None) or message.chat.id)
        db = getattr(container_ref, "db", None)
        has_db = db is not None and hasattr(db, "session")
        locked = False
        if has_db:
            # DB-33: pre-check both bounds (per-user AND global) inside a READ
            # transaction — no row is written here, so this never poisons the
            # session; failures are persisted atomically below.
            with contextlib.suppress(Exception):
                from database.repositories.telegram import SubscribeRateLimitRepository

                async with read_session(db) as r_ses:
                    locked = await SubscribeRateLimitRepository(r_ses).is_locked(
                        uid, settings=settings
                    )
        if locked:
            await message.answer(
                "\u0421\u043b\u0438\u0448\u043a\u043e\u043c \u043c\u043d\u043e\u0433\u043e \u043f\u043e\u043f\u044b\u0442\u043e\u043a. \u041f\u043e\u043f\u0440\u043e\u0431\u0443\u0439\u0442\u0435 \u043f\u043e\u0437\u0436\u0435."
            )
            return
        secret = (command.args or "").strip() if command else ""
        expected = (
            settings.telegram_subscribe_secret.get_secret_value()
            if settings.telegram_subscribe_secret
            else ""
        )
        if not expected or not hmac.compare_digest(
            secret.encode("utf-8"), expected.encode("utf-8")
        ):
            just_locked = False
            if has_db:
                # DB-33: ATOMIC + ATTEMPT-FIRST — the failed attempt is inserted
                # and the lock decision derived inside the SAME write
                # transaction, so parallel updates cannot all read a stale
                # count and bypass the limit. Persisted attempts survive
                # restarts; cleanup happens via the existing sweep worker.
                with contextlib.suppress(Exception):
                    from database.repositories.telegram import SubscribeRateLimitRepository

                    async with write_session(db) as w_ses:
                        just_locked = await SubscribeRateLimitRepository(
                            w_ses
                        ).record_failure(uid, settings=settings)
            if just_locked:
                await message.answer(
                    "\u0421\u043b\u0438\u0448\u043a\u043e\u043c \u043c\u043d\u043e\u0433\u043e \u043f\u043e\u043f\u044b\u0442\u043e\u043a. \u041f\u043e\u043f\u0440\u043e\u0431\u0443\u0439\u0442\u0435 \u043f\u043e\u0437\u0436\u0435."
                )
                return
            await message.answer(
                "\u041d\u0435\u0432\u0435\u0440\u043d\u0430\u044f \u0441\u0435\u043a\u0440\u0435\u0442\u043d\u0430\u044f \u0444\u0440\u0430\u0437\u0430. \u0414\u043e\u0441\u0442\u0443\u043f\u043d\u044b \u0442\u043e\u043b\u044c\u043a\u043e \u0430\u0434\u043c\u0438\u043d\u0438\u0441\u0442\u0440\u0430\u0442\u043e\u0440\u044b."
            )
            return
        with contextlib.suppress(Exception):
            await message.delete()
        db = getattr(container_ref, "db", None)
        if db is None:
            await message.answer(
                "\u0411\u0414 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u043d\u0430."
            )
            return
        from database.repositories.telegram import TelegramSubscriberRepository

        chat = message.chat
        async with write_session(db) as session:
            await TelegramSubscriberRepository(session).add(
                chat_id=chat.id, username=chat.username or ""
            )
        for notifier in getattr(container_ref, "notifiers", []):
            invalidate = getattr(notifier, "invalidate_subscribers", None)
            if callable(invalidate):
                invalidate()
        await message.answer(
            "\u2705 \u041f\u043e\u0434\u043f\u0438\u0441\u043a\u0430 \u043e\u0444\u043e\u0440\u043c\u043b\u0435\u043d\u0430! \u042d\u0442\u043e\u0442 \u0447\u0430\u0442 \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d \u0432 \u0440\u0430\u0441\u0441\u044b\u043b\u043a\u0443."
        )

    @dp.message(Command("unsubscribe"))
    async def cmd_unsubscribe(message: Message) -> None:
        db = getattr(container_ref, "db", None)
        if db is None:
            await message.answer(
                "\u0411\u0414 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u043d\u0430."
            )
            return
        from database.repositories.telegram import TelegramSubscriberRepository

        async with write_session(db) as session:
            removed = await TelegramSubscriberRepository(session).remove(message.chat.id)
        for notifier in getattr(container_ref, "notifiers", []):
            invalidate = getattr(notifier, "invalidate_subscribers", None)
            if callable(invalidate):
                invalidate()
        if removed:
            await message.answer(
                "\u0412\u044b \u043e\u0442\u043f\u0438\u0441\u0430\u043d\u044b \u043e\u0442 \u0440\u0430\u0441\u0441\u044b\u043b\u043a\u0438."
            )
        elif message.chat.id in (getattr(settings, "telegram_chat_id_list", []) or []):
            await message.answer(
                "\u042d\u0442\u043e\u0442 \u0447\u0430\u0442 \u0437\u0430\u0434\u0430\u043d \u0441\u0442\u0430\u0442\u0438\u0447\u0435\u0441\u043a\u0438 \u0432 TELEGRAM_CHAT_IDS \u2014 \u0443\u0434\u0430\u043b\u0438\u0442\u0435 \u0435\u0433\u043e \u0432 .env."
            )
        else:
            await message.answer(
                "\u042d\u0442\u043e\u0442 \u0447\u0430\u0442 \u043d\u0435 \u0431\u044b\u043b \u043f\u043e\u0434\u043f\u0438\u0441\u0430\u043d \u043d\u0430 \u0440\u0430\u0441\u0441\u044b\u043b\u043a\u0443."
            )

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
    sess = AiohttpSession(**kwargs)
    if not proxy:
        import socket

        sess._connector_init["family"] = socket.AF_INET
    return sess


class TelegramBot:
    """Wrapper running the aiogram Dispatcher as a background asyncio task."""

    def __init__(self, settings: Settings, container_ref: Any) -> None:
        self.settings = settings
        self.container_ref = container_ref
        self._task: asyncio.Task[None] | None = None
        self._bot: Any = None
        self.rotator = ProxyRotator(
            settings.get_telegram_proxies(),
            channel="telegram",
            metrics=getattr(container_ref, "metrics", None),
        )

    @property
    def bot(self) -> Any:
        return self._bot

    def start(self) -> None:
        if not self.settings.telegram_bot_token.get_secret_value():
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
        self._task = asyncio.create_task(self._run(), name="telegram_bot")

    def _make_bot(self) -> Any:
        from aiogram import Bot
        from aiogram.client.default import DefaultBotProperties

        session = build_telegram_session(self.settings, self.rotator)
        return Bot(
            token=self.settings.telegram_bot_token.get_secret_value(),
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

    async def run_forever(self) -> None:
        """Supervised entrypoint for AppContainer."""
        if not self.settings.telegram_bot_token.get_secret_value():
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
        await self._run()

    async def _run(self) -> None:
        stop: asyncio.Event = self.container_ref.stop_event
        try:
            self._bot = self._make_bot()
        except Exception as exc:
            log.error("telegram_bot_init_failed", error=str(exc))
            raise RuntimeError("telegram_bot_init_failed") from exc
        tg_n = next(
            (
                n
                for n in getattr(self.container_ref, "notifiers", [])
                if isinstance(n, TelegramNotifier)
            ),
            None,
        )
        if tg_n is not None:
            tg_n.bot = self._bot
            tg_n.rotator = self.rotator
        try:
            await self._poll_until_stopped(stop)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("telegram_bot_fatal", error=str(exc), error_type=type(exc).__name__)
            raise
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
        net_retries = 0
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
                if stop.is_set():
                    return
                raise RuntimeError("telegram_polling_exited")
            # Network drop: rotate the DPI-bypass strategy, reconnect, restart.
            await self.rotator.rotate(f"{type(network_exc).__name__}: {network_exc}")
            await self._close_bot_session()
            try:
                self._bot = self._make_bot()
            except Exception as init_exc:
                log.error("telegram_bot_reinit_failed", error=str(init_exc))
                raise RuntimeError("telegram_bot_reinit_failed") from init_exc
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
            backoff_sec = min(2.0 * (2**net_retries), 60.0)
            net_retries += 1
            log.warning("telegram_polling_restarted", backoff_sec=backoff_sec, attempt=net_retries)
            await asyncio.sleep(backoff_sec)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
