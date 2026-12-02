"""Discord notifier: embed cards, batched sending, 429 handling, DLQ on failure."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp
import structlog
from jinja2 import Template

from config.settings import QUALITY_NAMES, Settings
from models.events import EventType, NotificationEvent
from models.lot import Lot
from notify.base import BaseNotifier
from notify.proxy_pool import ProxyRotator
from utils.format import format_pct, format_price

log = structlog.get_logger(__name__)

RARITY_STYLE: dict[int, dict[str, Any]] = {
    0: {"name": "Обычная", "color": 0x9D9D9D},
    1: {"name": "Необычная", "color": 0x1EFF00},
    2: {"name": "Редкая", "color": 0x0070DD},
    3: {"name": "Особая", "color": 0xA335EE},
    4: {"name": "Исключительная", "color": 0xFF8000},
    5: {"name": "Легендарная", "color": 0xE5CC80},
}

EVENT_STYLE: dict[EventType, dict[str, Any]] = {
    EventType.LOT: {"emoji": "💰", "color": 0x2ECC71},
    EventType.MID_LOT: {"emoji": "🔧", "color": 0x3498DB},
    EventType.DUMP: {"emoji": "📉", "color": 0xE74C3C},
    EventType.META_EXIT: {"emoji": "🚪", "color": 0xE67E22},
    EventType.META_ENTER: {"emoji": "🚀", "color": 0x9B59B6},
    EventType.SEASON_PREWARN: {"emoji": "⏳", "color": 0xF1C40F},
    EventType.SEASON_START: {"emoji": "🌸", "color": 0x1ABC9C},
    EventType.SEASON_END: {"emoji": "🍂", "color": 0x95A5A6},
    EventType.SEASONAL_DROP: {"emoji": "🧊", "color": 0x5DADE2},
    EventType.SEASON_DIP_BUY: {"emoji": "🛒", "color": 0x58D68D},
}

DLQFactory = Callable[[dict[str, Any]], Awaitable[None]]


class DiscordNotifier(BaseNotifier):
    """Sends rich embeds to one or more Discord webhooks.

    Split routing: when a proxy pool is configured (``discord_proxy_urls`` /
    ``notify_proxy_urls``), webhook traffic goes through rotating SOCKS5/HTTP
    proxies (local byedpi strategies); otherwise it is sent directly. The
    shared ``session`` passed from the container is used only in direct mode.
    """

    channel = "discord"

    #: network-level failures that justify switching the DPI-bypass strategy
    NETWORK_ERRORS: tuple[type[BaseException], ...] = (
        aiohttp.ClientConnectorError,
        aiohttp.ServerDisconnectedError,
        TimeoutError,
        OSError,
    )

    def __init__(
        self,
        settings: Settings,
        session: aiohttp.ClientSession,
        dlq_factory: DLQFactory | None = None,
        template_path: Path | None = None,
    ) -> None:
        self.settings = settings
        self.session = session
        self.dlq_factory = dlq_factory
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=settings.notify_queue_size
        )
        template_file = template_path or (
            Path(__file__).resolve().parent.parent / "templates" / "discord_embed.json.j2"
        )
        self.template = Template(template_file.read_text(encoding="utf-8"))
        self._sent = 0
        self._failed = 0
        # --- proxy pool (DPI bypass) for notification traffic only ---
        try:
            from aiohttp_socks import ProxyConnector, ProxyError

            self.NETWORK_ERRORS = (*self.NETWORK_ERRORS, ProxyError)
            self._proxy_connector_cls: Any = ProxyConnector
        except ImportError:  # aiohttp-socks not installed -> direct only
            self._proxy_connector_cls = None
        self.rotator = ProxyRotator(settings.get_discord_proxies(), channel=self.channel)
        self._proxy_session: aiohttp.ClientSession | None = None
        if self.rotator.enabled and self._proxy_connector_cls is not None:
            self._rebuild_proxy_session()
            log.info(
                "discord_proxy_enabled",
                strategies=len(self.rotator.proxies),
                proxy=self._masked_current(),
            )
        else:
            log.info("discord_direct_route")

    def _masked_current(self) -> str:
        from utils.logging_config import mask_url_credentials

        current = self.rotator.current_proxy
        return mask_url_credentials(current) if current else ""

    def _rebuild_proxy_session(self) -> None:
        """(Re)create the long-lived proxy-backed session for the active strategy."""
        proxy = self.rotator.current_proxy
        if not proxy or self._proxy_connector_cls is None:
            return
        connector = self._proxy_connector_cls.from_url(proxy, rdns=True)
        timeout = aiohttp.ClientTimeout(total=self.settings.api_timeout_sec)
        self._proxy_session = aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False
        )

    def _active_session(self) -> aiohttp.ClientSession:
        """Long-lived session for the current route (proxy or direct)."""
        if self._proxy_session is not None and not self._proxy_session.closed:
            return self._proxy_session
        return self.session

    async def _rotate_proxy(self, reason: str) -> None:
        """Close the broken proxy session, switch strategy, reconnect."""
        await self.rotator.rotate(reason)
        if self._proxy_session is not None:
            with contextlib.suppress(Exception):
                await self._proxy_session.close()
            self._proxy_session = None
        self._rebuild_proxy_session()

    async def aclose(self) -> None:
        """Release the proxy session (the shared direct session is owned upstream)."""
        if self._proxy_session is not None:
            with contextlib.suppress(Exception):
                await self._proxy_session.close()
            self._proxy_session = None

    # ---------- embeds ----------
    def build_embed(
        self,
        lot: Lot,
        item_name: str,
        avg_price: float | None,
        next_price: float | None,
        market_min: float | None,
        title: str | None = None,
        icon_url: str | None = None,
        base_avg_price: float | None = None,
    ) -> dict[str, Any]:
        """Build a clean Russian Discord embed card for a profitable lot.

        ``avg_price`` is the average sale price of *this exact* upgrade tier;
        ``base_avg_price`` is the +0 (stock) average used only to show the
        markup of a upgraded lot ("Наценка к стоку (+0)") instead of a bogus
        negative "profit from average".
        """
        fee = self.settings.fee
        quality = max(0, min(lot.quality, 5))
        style = RARITY_STYLE[quality]
        rarity = QUALITY_NAMES.get(quality, str(quality))
        upgrade_label = f"+{lot.upgrade}"
        clean_name = item_name or lot.item_id
        item_label = f"{clean_name} {upgrade_label}"

        profit_next = (
            round(next_price * (1 - fee) - lot.price, 2) if next_price is not None else None
        )
        profit_next_pct = (
            round(profit_next / lot.price * 100.0, 1)
            if profit_next is not None and lot.price > 0
            else None
        )
        has_own_avg = avg_price is not None and lot.upgrade == 0
        profit_avg_pct: float | None = None
        if has_own_avg and avg_price is not None and lot.price > 0:
            profit_avg_pct = round((avg_price * (1 - fee) - lot.price) / lot.price * 100.0, 1)
        markup_pct: float | None = None
        if lot.upgrade > 0:
            reference = base_avg_price if base_avg_price is not None else avg_price
            if reference is not None and lot.price > 0:
                markup_pct = round((lot.price / reference - 1.0) * 100.0, 1)

        if lot.upgrade > 0:
            if markup_pct is not None:
                avg_field_name = "🏷️ Наценка к стоку (+0)"
                avg_field_value = f"{format_pct(markup_pct)} к базе (+0)"
            else:
                avg_field_name = "🏷️ Наценка к стоку (+0)"
                avg_field_value = f"Н/Д (нет продаж +{lot.upgrade})"
        else:
            avg_field_name = f"Профит от средней (-{self.settings.fee_pct:g}%)"
            avg_field_value = format_pct(profit_avg_pct)

        payload = {
            "title": title or f"Выгодный лот: {item_label}",
            "color": style["color"],
            "icon_url": icon_url or "",
            "item_label": item_label,
            "rarity": rarity,
            "upgrade": upgrade_label,
            "buyout_price": format_price(lot.price),
            "next_price": format_price(next_price) if next_price is not None else "Нет конкурентов",
            "profit_next": (
                f"{format_price(profit_next)} ({format_pct(profit_next_pct)})"
                if profit_next is not None
                else "Нет конкурентов"
            ),
            "market_min": format_price(market_min) if market_min is not None else "—",
            "avg_price": (
                format_price(avg_price)
                if avg_price is not None
                else f"Н/Д (нет продаж {upgrade_label})"
            ),
            "avg_field_name": avg_field_name,
            "avg_field_value": avg_field_value,
            "fee_pct": self.settings.fee_pct,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        raw = self.template.render(**payload)
        embed: dict[str, Any] = json.loads(raw)
        if icon_url:
            embed["thumbnail"] = {"url": icon_url}
        embed.setdefault("color", style["color"])
        return embed

    def render_event(self, event: NotificationEvent, item_name: str = "") -> dict[str, Any]:
        """BaseNotifier hook: Discord renders events as rich embeds."""
        icon_url = event.fields.get("icon_url") if isinstance(event.fields, dict) else None
        return self.build_event_embed(
            event, item_name=item_name, icon_url=str(icon_url) if icon_url else None
        )

    def build_event_embed(
        self,
        event: NotificationEvent,
        item_name: str = "",
        icon_url: str | None = None,
    ) -> dict[str, Any]:
        style = EVENT_STYLE.get(event.event_type, {"emoji": "🔔", "color": 0x7289DA})
        fields = [_discord_field(str(k), v) for k, v in event.fields.items() if k != "items"]
        if "items" in event.fields:
            fields.append(
                {
                    "name": "📦 Предметы",
                    "value": ", ".join(map(str, event.fields["items"]))[:1024],
                }
            )
        embed: dict[str, Any] = {
            "title": f"{style['emoji']} {event.title}",
            "description": item_name or event.item_id,
            "color": style["color"],
            "fields": fields,
            "timestamp": event.detected_at.isoformat(),
        }
        if icon_url:
            embed["thumbnail"] = {"url": icon_url}
        return embed


    # ---------- queue / sending ----------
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
                    "lot_sig": key,
                    "embed": renderable,
                    "detected_at": detected_at.isoformat(),
                    "chart_png": chart_png,
                }
            )
        except asyncio.QueueFull:
            log.warning("discord_queue_full_drop", lot_sig=key)

    @staticmethod
    async def _extract_retry_after(resp: aiohttp.ClientResponse) -> float:
        """Retry delay from Retry-After header or JSON body (Discord style)."""
        header = resp.headers.get("Retry-After")
        if header:
            try:
                return float(header)
            except (TypeError, ValueError):
                pass
        try:
            body = await resp.json()
            if isinstance(body, dict):
                return float(body.get("retry_after", 1.0))
        except Exception:
            pass
        return 1.0

    async def _send_one(self, payload: dict[str, Any]) -> bool:
        """Send one payload to every webhook; on 429 wait retry_after and retry.

        Network-level failures (proxy/DPI drops, timeouts) trigger a proxy
        strategy rotation and a reconnect-retry, up to ``len(proxies)``
        attempts before the payload goes to the DLQ. HTTP 4xx/429 responses
        never rotate the strategy (429 is handled via retry_after above).
        """
        hooks = self.settings.discord_webhooks
        if not hooks:
            log.info("discord_no_webhook_skip")
            return True
        ok = True
        for hook in hooks:
            body = {"embeds": [payload["embed"]]}
            attempts_left = 2  # up to 2 real retries after a 429 before DLQ
            net_attempts = max(1, len(self.rotator.proxies)) if self.rotator.enabled else 1
            while True:
                try:
                    chart_png = payload.get("chart_png")
                    session = self._active_session()
                    if chart_png:
                        form = aiohttp.FormData()
                        form.add_field(
                            "payload_json", json.dumps(body), content_type="application/json"
                        )
                        form.add_field(
                            "files[0]", chart_png, filename="chart.png",
                            content_type="image/png",
                        )
                        resp_cm = session.post(hook, data=form)
                    else:
                        resp_cm = session.post(hook, json=body)
                    async with resp_cm as resp:
                        if resp.status == 429 and attempts_left > 0:
                            retry_after = await self._extract_retry_after(resp)
                            log.warning("discord_429_wait", retry_after=retry_after)
                            await asyncio.sleep(min(retry_after, 30.0))
                            attempts_left -= 1
                            continue
                        if resp.status >= 400:
                            log.error("discord_send_failed", status=resp.status)
                            ok = False
                        else:
                            self._sent += 1
                except self.NETWORK_ERRORS as exc:
                    net_attempts -= 1
                    if self.rotator.enabled and net_attempts >= 0:
                        await self._rotate_proxy(f"{type(exc).__name__}: {exc}")
                        continue
                    log.error("discord_send_error", error=str(exc))
                    ok = False
                break
        return ok

    async def _send_batch(self, batch: list[dict[str, Any]]) -> None:
        for payload in batch:
            if not await self._send_one(payload):
                self._failed += 1
                if self.dlq_factory is not None:
                    try:
                        entry = {k: v for k, v in payload.items() if k != "chart_png"}
                        entry["channel"] = self.channel
                        await self.dlq_factory(entry)
                    except Exception as exc:
                        log.error("dlq_push_failed", error=str(exc))
            await asyncio.sleep(self.settings.notify_send_interval_sec / 10.0)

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
            if batch:
                await self._send_batch(batch)

    async def replay_dlq(self, payloads: list[dict[str, Any]]) -> tuple[int, int]:
        """Returns (sent, failed)."""
        sent = failed = 0
        for payload in payloads:
            if await self._send_one(payload):
                sent += 1
            else:
                failed += 1
        return sent, failed


def _discord_field(name: str, value: Any) -> dict[str, Any]:
    """One embed field with prices/percentages rendered in the clean format."""
    lowered = name.lower()
    text: Any
    if "pct" in lowered or "процент" in lowered:
        try:
            text = format_pct(float(value))
        except (TypeError, ValueError):
            text = str(value)
    elif any(
        key in lowered for key in ("price", "avg", "min", "buyout", "выкуп", "цена")
    ) and isinstance(value, (int, float)):
        text = format_price(value)
    else:
        text = str(value)
    return {"name": name, "value": text[:1024], "inline": True}
