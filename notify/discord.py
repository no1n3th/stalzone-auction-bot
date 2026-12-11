"""Discord notifier: embed cards, batched sending, 429 handling, DLQ on failure."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp
import structlog
from jinja2 import Template

from config.settings import Settings
from models.events import EventType, NotificationEvent
from models.lot import Lot
from notify.base import BaseNotifier
from notify.proxy_pool import ProxyRotator
from utils.format import format_pct, format_price
from utils.notify_card import (
    LOT_CARD_TITLE,
    RARITY_MAP,
    build_lot_card_fields,
    clamp_quality,
    footer_text,
)
from utils.rate_limiter import TokenBucket

log = structlog.get_logger(__name__)

#: Canonical rarity map (name + Discord int colour) — quality 0..5.
#: ``2`` is Особый (blue), ``3`` is Редкий (purple-pink); see utils.notify_card.
RARITY_STYLE: dict[int, dict[str, Any]] = {
    q: {"name": info["name"], "color": int(info["color"])} for q, info in RARITY_MAP.items()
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
        metrics: Any = None,
    ) -> None:
        self.settings = settings
        self.session = session
        self.dlq_factory = dlq_factory
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=settings.notify_queue_size
        )
        template_file = template_path or (
            Path(__file__).resolve().parent.parent / "templates" / "discord_lot.json.j2"
        )
        self.template = Template(template_file.read_text(encoding="utf-8"))
        self._sent = 0
        self._failed = 0
        self.item_names: dict[str, str] = {}
        self._hook_buckets: dict[str, TokenBucket] = {}
        # --- proxy pool (DPI bypass) for notification traffic only ---
        try:
            from aiohttp_socks import ProxyConnector, ProxyError

            self.NETWORK_ERRORS = (*self.NETWORK_ERRORS, ProxyError)
            self._proxy_connector_cls: Any = ProxyConnector
        except ImportError:  # aiohttp-socks not installed -> direct only
            self._proxy_connector_cls = None
        self.rotator = ProxyRotator(
            settings.get_discord_proxies(), channel=self.channel, metrics=metrics
        )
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
        market_min: float | None = None,
        title: str | None = None,
        icon_url: str | None = None,
        base_avg_price: float | None = None,
        db_records_count: int | None = None,
        has_chart: bool = False,
        detected_at: datetime | None = None,
        min_sample_size: int | None = None,
        has_own_avg: bool | None = None,
        lot_points: int | None = None,
    ) -> dict[str, Any]:
        """Build the reference Russian Discord embed card for a profitable lot.

        Layout (see ``templates/discord_lot.json.j2``): rarity-coloured strip,
        EXBO item icon as thumbnail, fixed title ``Выгодный лот обнаружен``,
        strictly ordered fields and a single-line footer with the DB record
        count and date (no native Discord ``timestamp`` field). When a price
        chart is attached it renders *inside* the card via
        ``attachment://chart.png``.

        ``avg_price`` is the average sale price of *this exact* tier; for
        upgraded lots without own sale statistics the "Профит от средней"
        field degrades to the stock markup marker ``+0``.
        """
        quality = clamp_quality(lot.quality)
        style = RARITY_STYLE[quality]
        clean_name = item_name or lot.item_id
        eff_min = self.settings.min_sample_size if min_sample_size is None else min_sample_size
        if has_own_avg is None:
            has_own_avg = avg_price is not None and (
                lot.upgrade == 0 or (db_records_count or 0) >= eff_min
            )
        fields = build_lot_card_fields(
            item_name=clean_name,
            upgrade=lot.upgrade,
            quality=quality,
            price=lot.price,
            next_price=next_price,
            avg_price=avg_price,
            fee_pct=self.settings.fee_pct,
            db_records_count=db_records_count,
            has_own_avg=has_own_avg,
            base_avg_price=base_avg_price,
            min_sample_size=(
                self.settings.min_sample_size if min_sample_size is None else min_sample_size
            ),
            lot_points=lot_points,
            start_time=lot.start_time,
            detected_at=detected_at,
        )
        payload = {
            "title": title or LOT_CARD_TITLE,
            "color": style["color"],
            "icon_url": icon_url or "",
            "fields": fields,
            "footer": footer_text(db_records_count, detected_at),
            "chart_attached": bool(has_chart),
        }
        raw = self.template.render(**payload)
        embed: dict[str, Any] = json.loads(raw)
        embed.pop("_rendered", None)
        return embed

    def render_event(self, event: NotificationEvent, item_name: str = "") -> dict[str, Any]:
        """BaseNotifier hook: Discord renders events as rich embeds."""
        icon_url = event.fields.get("icon_url") if isinstance(event.fields, dict) else None
        return self.build_event_embed(
            event,
            item_name=item_name,
            icon_url=str(icon_url) if icon_url else None,
            item_names=self.item_names,
        )

    def build_event_embed(
        self,
        event: NotificationEvent,
        item_name: str = "",
        icon_url: str | None = None,
        item_names: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if (
            isinstance(event.fields, dict)
            and isinstance(event.fields.get("card"), dict)
            and event.fields["card"].get("card") is True
        ):
            card = event.fields["card"]
            color_raw = str(card.get("color") or "#2ECC71").lstrip("#")
            try:
                color_int = int(color_raw, 16)
            except ValueError:
                color_int = 0x2ECC71
            embed_card: dict[str, Any] = {
                "title": str(card.get("title") or event.title),
                "color": color_int,
                "fields": [
                    {
                        "name": str(f.get("name", "")),
                        "value": str(f.get("value", "")),
                        "inline": bool(f.get("inline", False)),
                    }
                    for f in card.get("fields", [])
                ],
            }
            if card.get("icon_url"):
                embed_card["thumbnail"] = {"url": str(card["icon_url"])}
            if card.get("footer"):
                embed_card["footer"] = {"text": str(card["footer"])}
            return embed_card
        style = EVENT_STYLE.get(event.event_type, {"emoji": "🔔", "color": 0x7289DA})
        fields = [
            _discord_field(str(k), v, item_names=item_names)
            for k, v in event.fields.items()
            if k not in _HIDDEN_EVENT_FIELDS and v is not None
        ]
        embed: dict[str, Any] = {
            "title": f"{style['emoji']} {event.title}",
            "description": item_name or resolve_item_name(event.item_id, item_names),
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
        *,
        skip_dlq: bool = False,
    ) -> None:
        try:
            self.queue.put_nowait(
                {
                    "lot_sig": key,
                    "embed": renderable,
                    "detected_at": detected_at.isoformat(),
                    "chart_png": chart_png,
                    "skip_dlq": skip_dlq,
                }
            )
        except asyncio.QueueFull:
            log.warning("discord_queue_full_dlq", lot_sig=key)
            m = getattr(self, "metrics", None)
            if m is not None and hasattr(m, "inc"):
                m.inc("notify_queue_dropped")
            if not skip_dlq and self.dlq_factory is not None:
                try:
                    await self.dlq_factory(
                        {
                            "channel": self.channel,
                            "lot_sig": key,
                            "embed": renderable,
                            "detected_at": detected_at.isoformat(),
                            "skip_dlq": skip_dlq,
                        }
                    )
                except Exception as exc:
                    log.error("discord_queue_full_dlq_failed", error=str(exc))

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
        all_hooks = self.settings.discord_webhooks
        raw_hashes = payload.get("webhook_hashes")
        if isinstance(raw_hashes, list) and raw_hashes:
            wanted = {str(x) for x in raw_hashes if x}
            hooks = [
                h for h in all_hooks if hashlib.sha256(h.encode("utf-8")).hexdigest()[:16] in wanted
            ]
            if not hooks:
                log.info("discord_no_matching_webhook_skip")
                return True
        else:
            hooks = all_hooks
        if not hooks:
            log.info("discord_no_webhook_skip")
            return True
        ok = True
        failed_hashes: list[str] = []
        for hook in hooks:
            await self._hook_buckets.setdefault(
                hook, TokenBucket(capacity=5, refill_rate=2.5)
            ).acquire()
            body = {"embeds": [payload["embed"]], "allowed_mentions": {"parse": []}}
            attempts_left = 2  # up to 2 real retries after 429/5xx before DLQ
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
                            "files[0]",
                            chart_png,
                            filename="chart.png",
                            content_type="image/png",
                        )
                        resp_cm = session.post(hook, data=form)
                    else:
                        resp_cm = session.post(hook, json=body)
                    async with resp_cm as resp:
                        if resp.status == 429 and attempts_left > 0:
                            retry_after = await self._extract_retry_after(resp)
                            log.warning("discord_429_wait", retry_after=retry_after)
                            await asyncio.sleep(min(max(retry_after, 0.1), 30.0))
                            attempts_left -= 1
                            continue
                        if resp.status >= 500 and attempts_left > 0:
                            log.warning("discord_5xx_retry", status=resp.status)
                            await asyncio.sleep(1.0)
                            attempts_left -= 1
                            continue
                        if resp.status >= 400:
                            log.error("discord_send_failed", status=resp.status)
                            ok = False
                            failed_hashes.append(
                                hashlib.sha256(hook.encode("utf-8")).hexdigest()[:16]
                            )
                        else:
                            self._sent += 1
                except self.NETWORK_ERRORS as exc:
                    net_attempts -= 1
                    if self.rotator.enabled and net_attempts > 0:
                        await self._rotate_proxy(f"{type(exc).__name__}: {exc}")
                        continue
                    log.error("discord_send_error", error=str(exc) or type(exc).__name__)
                    ok = False
                    failed_hashes.append(hashlib.sha256(hook.encode("utf-8")).hexdigest()[:16])
                break
        if failed_hashes:
            payload["webhook_hashes"] = failed_hashes
        else:
            payload.pop("webhook_hashes", None)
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


def _fallback_artifact_names() -> dict[str, str]:
    """``item_id -> RU name`` straight from ``config/artifacts.yaml``.

    Cached forever (the tracked set is static): live bug — ``SEASON_START``
    fired before the items DB finished loading, so the season card leaked raw
    ids (``rn1z, wgwz, ...``). This fallback guarantees Russian names from the
    very first millisecond of the run.
    """
    global _FALLBACK_ARTIFACT_NAMES
    if _FALLBACK_ARTIFACT_NAMES is not None:
        return _FALLBACK_ARTIFACT_NAMES
    names: dict[str, str] = {}
    try:
        import yaml

        path = Path(__file__).resolve().parent.parent / "config" / "artifacts.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for art in data.get("artifacts") or []:
            if isinstance(art, dict) and art.get("item_id") and art.get("name"):
                names[str(art["item_id"])] = str(art["name"])
    except Exception as exc:  # pragma: no cover - config missing / broken yaml
        log.debug("artifact_names_fallback_unavailable", error=str(exc))
    _FALLBACK_ARTIFACT_NAMES = names
    return names


#: populated lazily by :func:`_fallback_artifact_names`
_FALLBACK_ARTIFACT_NAMES: dict[str, str] | None = None


def resolve_item_name(item_id: Any, item_names: dict[str, str] | None) -> str:
    """``rn1z`` -> ``Опал`` via the items DB, then ``config/artifacts.yaml``.

    Resolution order: caller-supplied ``item_names`` (live items DB), the
    cached artifacts-config fallback (always available offline) and only then
    the raw id itself — season cards must never leak machine codes.
    """
    text = str(item_id or "")
    if not text:
        return ""
    name = (item_names or {}).get(text)
    if name:
        return str(name)
    name = _fallback_artifact_names().get(text)
    if name:
        return str(name)
    return text


def resolve_item_names(ids: list[Any], item_names: dict[str, str] | None) -> str:
    """Comma-joined Russian item names with a safe fallback to raw ids."""
    return ", ".join(resolve_item_name(i, item_names) for i in ids if str(i))


#: Human-readable Russian labels for the raw machine field keys that used to
#: leak into live season notifications ("season", "period_days", ...).
#: Internal coefficients (``fast_adapt_weight``) and legacy technical keys
#: (``window_days``) are NOT part of user-facing cards any more.
EVENT_FIELD_LABELS_RU: dict[str, str] = {
    "season": "Сезон",
    "period_days": "Период анализа",
    "items": "Актуальные артефакты",
    "starts": "Начало сезона",
    "prewarn_days": "Предупреждение заранее",
    "quality": "Качество",
    "upgrade": "Заточка",
    "price": "Цена выкупа",
    "preseason_avg": "Средняя до сезона",
    "dip_line": "Уровень просадки",
    "drop_pct": "Падение",
    "note": "Примечание",
}

#: Technical/internal keys never shown in notification cards.
_HIDDEN_EVENT_FIELDS = frozenset(
    {"card", "icon_url", "chart_attached", "fast_adapt_weight", "window_days"}
)


def _discord_field(
    name: str, value: Any, item_names: dict[str, str] | None = None
) -> dict[str, Any]:
    """One embed field with RU labels and prices/percentages in clean format."""
    key = name.strip().lower()
    label = EVENT_FIELD_LABELS_RU.get(key, name)
    text: Any
    if isinstance(value, (list, tuple)):
        text = resolve_item_names(list(value), item_names)
    elif "pct" in key or "процент" in key:
        try:
            text = format_pct(float(value))
        except (TypeError, ValueError):
            text = str(value)
    elif any(h in key for h in ("price", "avg", "min", "buyout", "выкуп", "цена")) and isinstance(
        value, (int, float)
    ):
        text = format_price(value)
    else:
        text = str(value)
    return {"name": label, "value": text[:1024], "inline": True}
