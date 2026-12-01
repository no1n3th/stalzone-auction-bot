"""Async Stalcraft API client: OAuth2 client-credentials, retries, rate-limit sync."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any

import aiohttp
import structlog

from config.settings import Settings
from utils.circuit_breaker import CircuitBreaker
from utils.rate_limiter import TokenBucket

log = structlog.get_logger(__name__)

ITEMS_DB_REPO_API = (
    "https://api.github.com/repositories/589389462"  # EXBO-Studio/stalcraft-database
)
ITEMS_DB_RAW = (
    "https://raw.githubusercontent.com/EXBO-Studio/stalcraft-database/main/ru/listing.json"
)


class TokenInvalidError(Exception):
    pass


class StalcraftClient:
    def __init__(
        self,
        settings: Settings,
        session: aiohttp.ClientSession,
        rate_limiter: TokenBucket | None = None,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self.settings = settings
        self.session = session
        self.rate_limiter = rate_limiter
        self.breaker = breaker
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    # ---------- auth ----------
    async def _fetch_token(self) -> str:
        auth = base64.b64encode(
            f"{self.settings.client_id}:{self.settings.client_secret}".encode()
        ).decode()
        async with self.session.post(
            self.settings.exbo_url,
            data={"grant_type": "client_credentials", "scope": "read"},
            headers={
                "Authorization": f"Basic {auth}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        ) as resp:
            if resp.status in (400, 401):
                raise TokenInvalidError(f"oauth token rejected: {resp.status}")
            resp.raise_for_status()
            data = await resp.json()
        token = str(data["access_token"])
        expires_in = float(data.get("expires_in", 3600))
        self._token = token
        self._token_expires_at = time.monotonic() + max(60.0, expires_in - 60.0)
        log.info("oauth_token_refreshed", expires_in=expires_in)
        return token

    async def token(self) -> str:
        async with self._token_lock:
            if self._token is None or time.monotonic() >= self._token_expires_at:
                return await self._fetch_token()
            return self._token

    async def invalidate_token(self) -> None:
        async with self._token_lock:
            self._token = None
            self._token_expires_at = 0.0

    # ---------- low-level GET ----------
    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self.settings.base_api_url}/{self.settings.region}/{path.lstrip('/')}"
        retries = self.settings.api_max_retries
        for attempt in range(retries + 1):
            if self.breaker is not None and not self.breaker.allow():
                raise RuntimeError("circuit breaker open")
            if self.rate_limiter is not None:
                await self.rate_limiter.acquire()
            token = await self.token()
            try:
                async with self.session.get(
                    url,
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=aiohttp.ClientTimeout(total=self.settings.api_timeout_sec),
                ) as resp:
                    if self.rate_limiter is not None:
                        await self.rate_limiter.update_from_headers(resp.headers)
                    if resp.status == 401:
                        # token invalidated -> drop it, alert, refetch once
                        await self.invalidate_token()
                        log.error("api_401_token_invalidated", path=path)
                        if attempt == 0:
                            continue
                        raise TokenInvalidError("401 after token refresh")
                    if resp.status == 429:
                        retry_after = float(resp.headers.get("Retry-After", "1"))
                        log.warning("api_429_backoff", retry_after=retry_after)
                        await asyncio.sleep(min(retry_after, 30.0))
                        continue
                    if resp.status >= 500:
                        if attempt < retries:
                            await asyncio.sleep(min(2.0**attempt, 10.0))
                            continue
                        resp.raise_for_status()
                    resp.raise_for_status()
                    if self.breaker is not None:
                        self.breaker.on_success()
                    return await resp.json()
            except (TimeoutError, aiohttp.ClientError) as exc:
                if self.breaker is not None:
                    self.breaker.on_failure()
                if attempt < retries:
                    await asyncio.sleep(min(2.0**attempt, 10.0))
                    continue
                raise RuntimeError(f"api request failed: {exc}") from exc
        raise RuntimeError("api retries exhausted")

    # ---------- auction ----------
    async def get_lots(self, item_id: str, limit: int = 200) -> list[dict[str, Any]]:
        """GET /{region}/auction/{item_id}/lots (limit <= 200)."""
        limit = max(1, min(limit, 200))
        data = await self._get_json(
            f"auction/{item_id}/lots", params={"limit": limit, "sort": "buyout_price"}
        )
        if isinstance(data, dict):
            lots: list[dict[str, Any]] = data.get("lots", data.get("data")) or []
            return list(lots)
        return list(data or [])

    async def get_history(self, item_id: str, limit: int = 200) -> list[dict[str, Any]]:
        """GET /{region}/auction/{item_id}/history."""
        limit = max(1, min(limit, 200))
        data = await self._get_json(f"auction/{item_id}/history", params={"limit": limit})
        if isinstance(data, dict):
            prices: list[dict[str, Any]] = data.get("prices", data.get("data")) or []
            return list(prices)
        return list(data or [])

    # ---------- items db ----------
    async def sync_items_db(self, dest: Path) -> int:
        """Refresh the local items cache from stalcraft-database listing.json."""
        async with self.session.get(ITEMS_DB_RAW) as resp:
            resp.raise_for_status()
            data = await resp.json(content_type=None)
        out: dict[str, dict[str, Any]] = {}
        categories = data if isinstance(data, list) else data.get("data", [])
        for entry in categories:
            for item in entry.get("items", []):
                item_id = str(item.get("id", "")).lower()
                name = item.get("name")
                if isinstance(name, dict):
                    name = name.get("ru") or next(iter(name.values()), item_id)
                if item_id:
                    out[item_id] = {"name": str(name or item_id)}
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        log.info("items_db_synced", count=len(out))
        return len(out)


def load_items_db_cache(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v.get("name", k)) for k, v in data.items()}
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}


def get_icon_url(item_id: str) -> str:
    return (
        "https://raw.githubusercontent.com/EXBO-Studio/stalcraft-database"
        f"/main/icons/{item_id}.png"
    )


# ---------- cgroup memory helpers (OOM watchdog) ----------
def cgroup_memory_limit_bytes() -> int | None:
    """cgroup v2 then v1; None when not applicable."""
    for path in (Path("/sys/fs/cgroup/memory.max"),):
        try:
            value = path.read_text().strip()
            if value != "max":
                return int(value)
        except (OSError, ValueError):
            pass
    try:
        return int(Path("/sys/fs/cgroup/memory/memory.limit_in_bytes").read_text().strip())
    except (OSError, ValueError):
        return None


def cgroup_memory_usage_bytes() -> int | None:
    for path in (
        Path("/sys/fs/cgroup/memory.current"),
        Path("/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    ):
        try:
            return int(path.read_text().strip())
        except (OSError, ValueError):
            continue
    return None
