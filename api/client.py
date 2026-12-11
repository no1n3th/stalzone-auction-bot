"""Async Stalzone API client (eapi.stalzone.com).

Authentication follows the Stalzone / EXBO app-registration docs:

* ``auth_method == "secret"`` (recommended): Secret Based Auth — every request
  carries ``Client-Id`` / ``Client-Secret`` headers, no OAuth tokens at all.
* ``auth_method == "token"`` (compat): OAuth2 ``client_credentials`` grant
  against ``exbo_url`` with a mandatory empty ``scope=""``.

A 401 response means the manually managed secret was revoked, so it is fatal:
the client logs an error, bumps the ``auth_errors`` metric and raises
:class:`TokenInvalidError` instead of retrying. Rate limiting (TokenBucket),
circuit breaking and 429/5xx backoff behave exactly as before.

The item database lives in the EXBO-Studio/stalzone-database GitHub repo with
a per-category layout (``ru/items/<category>/<subcat>/<id>.json``); ids are
CASE-SENSITIVE and must never be lower-cased.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import random
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import structlog

from config.icons import (
    ARTEFACT_ICON_DIR,
    ARTEFACT_ICON_PREFIX,
    ARTEFACT_SUBCATEGORIES,
    artifact_icon_url,
    icon_category_for_id,
)
from config.icons import icon_url_for as _notify_icon_url_for
from config.settings import Settings
from utils.circuit_breaker import CircuitBreaker, CircuitOpenError
from utils.rate_limiter import TokenBucket

log = structlog.get_logger(__name__)

ITEMS_DB_REPO = "EXBO-Studio/stalzone-database"
ITEMS_DB_REF = "main"
GITHUB_TREE_API = f"https://api.github.com/repos/{ITEMS_DB_REPO}/git/trees/{ITEMS_DB_REF}"
ITEMS_DB_RAW_BASE = f"https://raw.githubusercontent.com/{ITEMS_DB_REPO}/{ITEMS_DB_REF}"
#: single-archive download used on cold start (empty SHA cache) instead of
#: thousands of per-file raw requests
ITEMS_DB_ZIP_URL = f"https://github.com/{ITEMS_DB_REPO}/archive/refs/heads/{ITEMS_DB_REF}.zip"
#: max concurrent per-file downloads during incremental items-db updates
_ITEMS_DOWNLOAD_CONCURRENCY = 10


class TokenInvalidError(Exception):
    """Fatal authentication failure: the app secret was revoked/expired."""


class PermanentApiError(RuntimeError):
    """Non-retryable client error (400/404/410/422) that must not trip the circuit breaker."""


class ApiCallTimeoutError(TimeoutError):
    """Total deadline exceeded across retries/backoff (counted as failure by breaker)."""


@dataclass(frozen=True)
class LotsPage:
    lots: list[dict[str, Any]]
    total: int | None = None


def _parse_retry_after(header_val: str | None) -> float:
    if header_val is None:
        return 1.0
    try:
        return min(max(float(header_val), 0.0), 30.0)
    except (TypeError, ValueError):
        return 1.0


def _atomic_write_text(dest: Path, text: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()


def _atomic_write_json(dest: Path, data: Any) -> None:
    _atomic_write_text(dest, json.dumps(data, ensure_ascii=False, separators=(",", ":")))


class StalzoneClient:
    """Stalzone auction API client (kept under the historical class name)."""

    def __init__(
        self,
        settings: Settings,
        session: aiohttp.ClientSession,
        rate_limiter: TokenBucket | None = None,
        breaker: CircuitBreaker | None = None,
        metrics: Any = None,
    ) -> None:
        self.settings = settings
        self.session = session

        self.rate_limiter = rate_limiter
        self.breaker = breaker
        self.metrics = metrics
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    # ---------- auth ----------
    def _inc_auth_error(self) -> None:
        if self.metrics is not None:
            with contextlib.suppress(Exception):  # metrics must never break flow
                self.metrics.inc("auth_errors")

    async def _fetch_token(self) -> str:
        """OAuth2 client_credentials fallback (auth_method == "token").

        Per the EXBO docs the ``scope`` parameter is REQUIRED and must be empty.
        """
        auth = base64.b64encode(
            f"{self.settings.client_id}:{self.settings.client_secret.get_secret_value()}".encode()
        ).decode()
        async with self.session.post(
            self.settings.exbo_url,
            data={"grant_type": "client_credentials", "scope": ""},
            headers={
                "Authorization": f"Basic {auth}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        ) as resp:
            if resp.status in (400, 401):
                self._inc_auth_error()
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

    async def _auth_headers(self) -> dict[str, str]:
        """Per-request auth headers for the configured auth method."""
        if self.settings.auth_method == "secret":
            return {
                "Client-Id": self.settings.client_id,
                "Client-Secret": self.settings.client_secret.get_secret_value(),
            }
        return {"Authorization": f"Bearer {await self.token()}"}

    # ---------- low-level GET ----------
    async def _get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        total_timeout_sec: float | None = None,
    ) -> Any:
        url = f"{self.settings.base_api_url.rstrip('/')}/{path.lstrip('/')}"
        retries = self.settings.api_max_retries
        per_req = max(0.05, float(self.settings.api_timeout_sec))
        budget = (
            float(total_timeout_sec) if total_timeout_sec is not None else per_req * (retries + 1)
        )
        deadline = time.monotonic() + max(0.05, budget)

        def _rem() -> float:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise ApiCallTimeoutError(f"api call deadline exceeded ({budget:.2f}s): {path}")
            return rem

        cm = self.breaker.probe(key=path) if self.breaker is not None else contextlib.nullcontext()
        try:
            with cm as probe:
                for attempt in range(retries + 1):
                    rem = _rem()
                    if self.rate_limiter is not None:
                        try:
                            await asyncio.wait_for(self.rate_limiter.acquire(), timeout=rem)
                        except TimeoutError as exc:
                            if probe is not None:
                                probe.verdict = "failure"
                            raise ApiCallTimeoutError(
                                f"rate limiter wait exceeded deadline: {path}"
                            ) from exc
                    rem = _rem()
                    headers = await self._auth_headers()
                    try:
                        async with (
                            asyncio.timeout(min(per_req, rem)),
                            self.session.get(
                                url,
                                params=params,
                                headers=headers,
                                timeout=aiohttp.ClientTimeout(total=min(per_req, rem)),
                            ) as resp,
                        ):
                            if self.rate_limiter is not None:
                                await self.rate_limiter.update_from_headers(resp.headers)
                            if resp.status == 401:
                                if probe is not None:
                                    probe.verdict = None
                                self._inc_auth_error()
                                log.error("api_401_fatal_auth", path=path)
                                raise TokenInvalidError(
                                    f"authentication rejected (HTTP 401): {path}"
                                )
                            if resp.status == 429:
                                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                                if retry_after > _rem():
                                    if probe is not None:
                                        probe.verdict = "failure"
                                    raise ApiCallTimeoutError(
                                        f"api 429 retry-after exceeds deadline: {path}"
                                    )
                                log.warning("api_429_backoff", retry_after=retry_after)
                                await asyncio.sleep(retry_after)
                                continue
                            if 400 <= resp.status < 500:
                                if probe is not None:
                                    probe.verdict = None
                                raise PermanentApiError(f"HTTP {resp.status}: {path}")
                            if resp.status >= 500:
                                if probe is not None:
                                    probe.verdict = "failure"
                                if attempt < retries:
                                    delay = min(2.0**attempt, 10.0)
                                    sleep_for = delay + random.uniform(0.0, 0.3 * delay)
                                    if sleep_for > _rem():
                                        raise ApiCallTimeoutError(
                                            f"api backoff exceeds deadline: {path}"
                                        )
                                    await asyncio.sleep(sleep_for)
                                    continue
                                raise RuntimeError(f"api server error HTTP {resp.status}: {path}")
                            resp.raise_for_status()
                            data = await resp.json()
                            if probe is not None:
                                probe.verdict = "success"
                            return data
                    except (PermanentApiError, TokenInvalidError, ApiCallTimeoutError):
                        raise
                    except (TimeoutError, aiohttp.ClientError) as exc:
                        if probe is not None:
                            probe.verdict = "failure"
                        if (deadline - time.monotonic()) <= 0.01:
                            raise ApiCallTimeoutError(
                                f"api call deadline exceeded: {path}"
                            ) from exc
                        if attempt < retries:
                            delay = min(2.0**attempt, 10.0)
                            sleep_for = delay + random.uniform(0.0, 0.3 * delay)
                            if sleep_for > _rem():
                                raise ApiCallTimeoutError(
                                    f"api retry sleep exceeds deadline: {path}"
                                ) from exc
                            await asyncio.sleep(sleep_for)
                            continue
                        if isinstance(exc, TimeoutError):
                            raise ApiCallTimeoutError(f"api request timed out: {path}") from exc
                        raise RuntimeError(f"api request failed: {exc}") from exc
                raise ApiCallTimeoutError(f"api retries exhausted within deadline: {path}")
        except ApiCallTimeoutError:
            if probe is not None:
                probe.verdict = "failure"
            raise
        except CircuitOpenError:
            raise

    # ---------- auction ----------
    async def get_lots(
        self,
        item_id: str,
        limit: int = 200,
        *,
        offset: int = 0,
        sort: str = "buyout_price",
        order: str = "asc",
    ) -> LotsPage:
        """GET /{region}/auction/{item_id}/lots (limit <= 200).

        Item ids are case-sensitive and passed through verbatim.
        """
        limit = max(1, min(limit, 200))
        params: dict[str, Any] = {
            "limit": limit,
            "sort": sort,
            "order": order,
            "additional": "true",
        }
        if offset > 0:
            params["offset"] = int(offset)
        data = await self._get_json(
            self.settings.auction_lots_path(item_id),
            params=params,
        )
        total: int | None = None
        if isinstance(data, dict):
            if "lots" not in data and "data" not in data:
                if self.metrics is not None:
                    self.metrics.inc("api_payload_unexpected")
                raise RuntimeError("unexpected payload shape")
            raw_total = data.get("total")
            if raw_total is not None:
                try:
                    total = int(raw_total)
                except (TypeError, ValueError):
                    total = None
            lots: list[dict[str, Any]] = list(data.get("lots", data.get("data")) or [])
        else:
            lots = list(data or [])
        if self.metrics is not None and offset == 0:
            if total is not None and total > len(lots):
                self.metrics.inc("lots_truncated")
            elif total is None and len(lots) >= limit:
                self.metrics.inc("lots_possibly_truncated")
        return LotsPage(lots=lots, total=total)

    async def get_history(self, item_id: str, limit: int = 200) -> list[dict[str, Any]]:
        """GET /{region}/auction/{item_id}/history with offset paging up to ``limit`` (F-19)."""
        target = max(1, min(int(limit), 1000))
        out: list[dict[str, Any]] = []
        offset = 0
        while len(out) < target:
            page_limit = min(200, target - len(out))
            params: dict[str, Any] = {"limit": page_limit, "additional": "true"}
            if offset > 0:
                params["offset"] = offset
            data = await self._get_json(self.settings.auction_history_path(item_id), params=params)
            if isinstance(data, dict):
                if "prices" not in data and "data" not in data:
                    if self.metrics is not None:
                        self.metrics.inc("api_payload_unexpected")
                    raise RuntimeError("unexpected payload shape")
                page = list(data.get("prices", data.get("data")) or [])
            else:
                page = list(data or [])
            if not page:
                break
            out.extend(page)
            if len(page) < page_limit:
                break
            offset += len(page)
        return out[:target]

    # ---------- items db (EXBO-Studio/stalzone-database) ----------
    #: artefact icons live under global/icons/artefact/<sub_category>/<id>.png
    #: (verified live tree: icons are NOT language-scoped — a "ru/icons/..."
    #: path 404s; folder is singular "artefact"; exactly 5 sub-categories).
    ARTEFACT_ICON_PREFIX = ARTEFACT_ICON_DIR + "/"
    ARTEFACT_SUBCATEGORIES = ("biochemical", "electrophysical", "gravity", "other_arts", "thermal")

    @classmethod
    def build_artefact_icon_map(cls, entries: list[dict[str, Any]]) -> dict[str, str]:
        """Map ``item_id -> "global/icons/artefact/<sub_category>/<item_id>.png"``.

        Scans every blob path of the GitHub tree inside ``global/icons/artefact/``
        (all five sub-category folders) and keeps the full relative icon path
        per item id so cards get a valid raw.githubusercontent URL instead of
        the previously guessed (and 404-ing) ``artefacts`` plural path.
        """
        mapping: dict[str, str] = {}
        for entry in entries or []:
            if entry.get("type") != "blob":
                continue
            path = str(entry.get("path", ""))
            if not path.lower().startswith(cls.ARTEFACT_ICON_PREFIX.lower()) or not path.endswith(
                ".png"
            ):
                continue
            rel = path[len(cls.ARTEFACT_ICON_PREFIX) :]
            parts = rel.split("/")
            if len(parts) != 2:
                continue
            sub_category, filename = parts
            if sub_category not in cls.ARTEFACT_SUBCATEGORIES:
                continue
            item_id = filename[: -len(".png")]
            if item_id:
                # case-insensitive registration (live bug: repository file
                # names like y5vw.png vs Stalzone API ids like Y5VW): keep the
                # first spelling as the canonical key and mirror it under the
                # lowercase key so any API casing resolves to the exact path.
                mapping.setdefault(item_id, path)
                mapping.setdefault(item_id.lower(), path)
        return mapping

    @staticmethod
    def _parse_tree_entry(path: str) -> tuple[str, str] | None:
        """Return ``(id, category_path)`` for a ru/items JSON blob path."""
        parts = path.split("/")
        if len(parts) < 4 or parts[0] != "ru" or parts[1] != "items" or not path.endswith(".json"):
            return None
        item_id = Path(path).stem
        category_path = "/".join(parts[2:-1])  # <category>[/<subcat>...]
        return item_id, category_path

    @classmethod
    def _item_icon_category(
        cls, item_id: str, category_path: str, artefact_icons: dict[str, str]
    ) -> str:
        """Exact icon category for an item — never a guessed ``amulet``.

        Artefacts always resolve to the precise tree location
        ``artefact/<sub_category>`` (singular folder, five sub-categories),
        so items_db stores ``global/icons/artefact/{sub}/{id}.png`` verbatim;
        other categories keep their own ``ru/items`` layout path.
        """
        artefact_path = artefact_icons.get(item_id) or artefact_icons.get(str(item_id).lower())
        if not artefact_path:
            # case-insensitive fallback (repo file names may differ from the
            # Stalzone API id casing: y5vw.png vs Y5VW)
            lowered = str(item_id).lower()
            for iid, pth in artefact_icons.items():
                if str(iid).lower() == lowered and pth:
                    artefact_path = pth
                    break
        if artefact_path:
            # exact tree location: "<prefix><sub>/<id>.png" -> "<prefix><sub>"
            rel = artefact_path[len(cls.ARTEFACT_ICON_PREFIX) :]
            return cls.ARTEFACT_ICON_PREFIX + rel.split("/")[0]
        cat = (category_path or "").strip("/")
        if cat == ARTEFACT_ICON_PREFIX or cat.startswith(f"{ARTEFACT_ICON_PREFIX}/"):
            # items live under ru/items/artefact/... but icons need the real
            # sub-category from the tree; without it there is no valid guess
            return ""
        return cat

    @staticmethod
    def _build_items_from_zip(
        archive: bytes,
        cached_db: dict[str, dict[str, Any]],
        artefact_icons: dict[str, str] | None = None,
    ) -> int:
        """Parse ``ru/items/**/*.json`` from an in-memory zip snapshot.

        Used on cold start so thousands of item files arrive with a single
        HTTP request instead of one raw.githubusercontent call per file.
        ``artefact_icons`` (from the GitHub tree) maps ids to their exact
        ``global/icons/artefact/<sub>/<id>.png`` path — it is applied here too so
        even cold-started items never receive a guessed ``amulet`` icon URL.
        Returns the number of items added/updated.
        """
        import io
        import zipfile

        updated = 0
        icons = artefact_icons or {}
        try:
            zf = zipfile.ZipFile(io.BytesIO(archive))
        except (zipfile.BadZipFile, OSError) as exc:
            log.warning("items_db_zip_invalid", error=str(exc))
            return 0
        max_uncompressed_total = 1024 * 1024 * 1024
        max_uncompressed_file = 20 * 1024 * 1024
        with zf:
            infos = zf.infolist()
            if sum(i.file_size for i in infos) > max_uncompressed_total or any(
                i.file_size > max_uncompressed_file for i in infos
            ):
                raise RuntimeError("items_db zip uncompressed size exceeds limit")
            for name in zf.namelist():
                # entries are prefixed with "<repo>-<ref>/"
                _, _, rel = name.partition("/")
                parsed = StalzoneClient._parse_tree_entry(rel)
                if parsed is None:
                    continue
                item_id, category_path = parsed
                try:
                    item = json.loads(zf.read(name).decode("utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(item, dict):
                    continue
                icon_category = StalzoneClient._item_icon_category(item_id, category_path, icons)
                icon_path = _resolve_icon_path(icons, item_id)
                entry: dict[str, Any] = {
                    "name": _extract_item_name(item, fallback=item_id),
                    "category": category_path,
                    # exact tree path wins over the id-cased guess (raw URLs
                    # are case-sensitive: y5vw.png != Y5VW.png -> 404)
                    "icon_url": (
                        f"{ITEMS_DB_RAW_BASE}/{icon_path}"
                        if icon_path
                        else _fallback_artefact_icon_url(item_id, icon_category)
                    ),
                }
                if icon_path:
                    entry["icon_path"] = icon_path
                cached_db[item_id] = entry
                updated += 1
        return updated

    async def _download_changed_items(
        self,
        downloads: list[tuple[str, str, str]],
        cached_db: dict[str, dict[str, Any]],
        artefact_icons: dict[str, str] | None = None,
    ) -> int:
        """Fetch changed item JSONs with bounded concurrency; returns count."""
        sem = asyncio.Semaphore(_ITEMS_DOWNLOAD_CONCURRENCY)
        timeout = aiohttp.ClientTimeout(total=self.settings.api_timeout_sec)
        done_count = 0
        icons = artefact_icons or {}

        async def fetch(item_id: str, category_path: str, url: str) -> None:
            nonlocal done_count
            async with sem:
                try:
                    async with self.session.get(url, timeout=timeout) as resp:
                        if resp.status != 200:
                            return
                        item = await resp.json(content_type=None)
                except (TimeoutError, aiohttp.ClientError, json.JSONDecodeError):
                    return
            if not isinstance(item, dict):
                return
            icon_category = self._item_icon_category(item_id, category_path, icons)
            icon_path = _resolve_icon_path(icons, item_id)
            entry: dict[str, Any] = {
                "name": _extract_item_name(item, fallback=item_id),
                "category": category_path,
                "icon_url": (
                    f"{ITEMS_DB_RAW_BASE}/{icon_path}"
                    if icon_path
                    else _fallback_artefact_icon_url(item_id, icon_category)
                ),
            }
            if icon_path:
                entry["icon_path"] = icon_path
            cached_db[item_id] = entry
            done_count += 1

        await asyncio.gather(*(fetch(*d) for d in downloads))
        return done_count

    async def sync_items_db(
        self, dest: Path, sha_cache_path: Path | None = None
    ) -> tuple[int, list[str]]:
        """Incrementally refresh the local items cache via the GitHub Trees API.

        Uses ``If-None-Match``/ETag so an unchanged repository short-circuits
        with HTTP 304 and zero payload downloads. Only blobs whose SHA changed
        since the previous run are downloaded (bounded by a semaphore); any
        GitHub failure falls back to the existing local ``items_db.json``.

        Returns ``(total_items, new_item_ids)`` where ``new_item_ids`` are the
        case-sensitive ids that appeared in the DB for the first time.
        """
        sha_file = sha_cache_path or dest.with_name("items_db_sha.json")
        cached_db: dict[str, dict[str, Any]] = {}
        if dest.exists():
            try:
                loaded = json.loads(dest.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cached_db = {str(k): dict(v) for k, v in loaded.items() if isinstance(v, dict)}
            except (OSError, json.JSONDecodeError):
                pass
        old_sha: dict[str, str] = {}
        with contextlib.suppress(OSError, json.JSONDecodeError):
            old_sha = json.loads(sha_file.read_text(encoding="utf-8"))
        etag_file = sha_file.with_suffix(".etag")
        old_etag = etag_file.read_text(encoding="utf-8").strip() if etag_file.exists() else ""

        entries: list[dict[str, Any]] = []
        new_etag = ""
        not_modified = False
        try:
            headers = {"Accept": "application/vnd.github+json"}
            if old_etag and cached_db:
                headers["If-None-Match"] = old_etag
            async with self.session.get(
                GITHUB_TREE_API,
                params={"recursive": "1"},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self.settings.api_timeout_sec),
            ) as resp:
                if resp.status == 304:
                    # Repository unchanged since the previous check: done.
                    not_modified = True
                elif resp.status == 403:
                    raise RuntimeError("github api rate limited")
                else:
                    resp.raise_for_status()
                    new_etag = resp.headers.get("ETag", "")
                    tree_doc = await resp.json(content_type=None)
                    if tree_doc.get("truncated"):
                        log.warning("items_db_tree_truncated_fallback_local")
                        return len(cached_db), []
                    entries = [e for e in tree_doc.get("tree", []) if e.get("type") == "blob"]
        except Exception as exc:
            log.warning("items_db_github_unavailable_fallback_local", error=str(exc))
            return len(cached_db), []
        if not_modified:
            log.debug("items_db_not_modified")
            return len(cached_db), []

        prev_ids = set(cached_db)
        # Full artefact icon paths from the tree: item_id ->
        # "global/icons/artefact/<sub_category>/<item_id>.png" (5 sub-categories).
        artefact_icons = self.build_artefact_icon_map(entries)
        new_sha: dict[str, str] = {}
        downloads: list[tuple[str, str, str]] = []  # (item_id, category_path, url)
        for entry in entries:
            parsed = self._parse_tree_entry(str(entry.get("path", "")))
            if parsed is None:
                continue
            item_id, category_path = parsed
            blob_sha = str(entry.get("sha", ""))
            key = f"{item_id}\x00{category_path}"
            new_sha[key] = blob_sha
            unchanged = (
                blob_sha
                and old_sha.get(key) == blob_sha
                and item_id in cached_db
                and cached_db[item_id].get("category") == category_path
            )
            if not unchanged:
                url = f"{ITEMS_DB_RAW_BASE}/ru/items/{category_path}/{item_id}.json"
                downloads.append((item_id, category_path, url))

        if not cached_db:
            old_sha = {}
        cold_start = not old_sha and not cached_db
        if cold_start and downloads:
            try:
                max_zip_bytes = 300 * 1024 * 1024
                async with self.session.get(
                    ITEMS_DB_ZIP_URL,
                    timeout=aiohttp.ClientTimeout(total=max(self.settings.api_timeout_sec, 120)),
                ) as resp:
                    resp.raise_for_status()
                    chunks = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        chunks.extend(chunk)
                        if len(chunks) > max_zip_bytes:
                            raise RuntimeError("items_db zip exceeds size limit")
                    archive = bytes(chunks)
                updated = await asyncio.to_thread(
                    self._build_items_from_zip, archive, cached_db, artefact_icons
                )
                log.info("items_db_cold_start_zip", updated=updated)
            except Exception as exc:
                log.warning("items_db_zip_fallback_per_file", error=str(exc))
                updated = await self._download_changed_items(downloads, cached_db, artefact_icons)
        else:
            updated = await self._download_changed_items(downloads, cached_db, artefact_icons)

        tree_ids = {k.split("\x00", 1)[0] for k in new_sha}
        if tree_ids and updated >= len(downloads):
            for stale in [i for i in list(cached_db) if i not in tree_ids]:
                cached_db.pop(stale, None)
        dest.parent.mkdir(parents=True, exist_ok=True)
        for item_id, icon_path in artefact_icons.items():
            raw_entry = cached_db.get(item_id)
            if not isinstance(raw_entry, dict):
                continue
            entry = raw_entry
            entry["icon_path"] = icon_path
            entry["icon_url"] = f"{ITEMS_DB_RAW_BASE}/{icon_path}"
        await asyncio.to_thread(_atomic_write_json, dest, cached_db)
        persisted_sha = {k: v for k, v in new_sha.items() if k.split("\x00", 1)[0] in cached_db}
        try:
            await asyncio.to_thread(
                _atomic_write_text, sha_file, json.dumps(persisted_sha, ensure_ascii=False)
            )
            if new_etag and updated >= len(downloads):
                await asyncio.to_thread(_atomic_write_text, etag_file, new_etag)
        except OSError:
            log.warning("items_db_sha_cache_write_failed", path=str(sha_file))
        if downloads and updated == 0 and not cached_db:
            log.warning("items_db_sync_zero_updated_fallback_local", downloads=len(downloads))
        new_ids = sorted(set(cached_db) - prev_ids)
        log.info("items_db_synced", count=len(cached_db), updated=updated, new_items=len(new_ids))
        return len(cached_db), new_ids


def _resolve_icon_path(icons: dict[str, str], item_id: str) -> str:
    """Case-insensitive lookup of an item's exact repo icon path.

    ``build_artefact_icon_map`` registers every tree file under both its
    original and lowercase spellings; Stalzone API ids can differ from the
    repository file names by letter case (y5vw.png vs Y5VW), so items_db
    must always receive the *exact* tree path regardless of id casing.
    """
    if not icons:
        return ""
    direct = icons.get(item_id)
    if direct:
        return str(direct)
    lowered = str(item_id).lower()
    direct = icons.get(lowered)
    if direct:
        return str(direct)
    for iid, pth in icons.items():
        if str(iid).lower() == lowered and pth:
            return str(pth)
    return ""


def _fallback_artefact_icon_url(item_id: str, category_path: str = "") -> str:
    """Direct raw artefact icon URL for items missing from the GitHub tree.

    Priority: an ``artefact/{sub}`` segment inside the item's own category
    path (real repo layout) -> the curated id -> sub-category map -> the
    generic ``other_arts`` folder. Never returns a guessed ``amulet`` path:
    the URL always points at one of the five real artefact sub-categories.
    """
    sub = ""
    parts = [p for p in str(category_path or "").split("/") if p]
    if "artefact" in parts:
        idx = len(parts) - 1 - parts[::-1].index("artefact")
        if idx + 1 < len(parts):
            candidate = parts[idx + 1].lower()
            if candidate in ARTEFACT_SUBCATEGORIES:
                sub = candidate
    if not sub:
        sub = icon_category_for_id(item_id)
    return artifact_icon_url(item_id, sub)


def _extract_item_name(item: dict[str, Any], fallback: str = "") -> str:
    """Take the RU display name from ``name.lines.ru`` (fallback ``name.lines.en``)."""
    lines = item.get("name")
    if isinstance(lines, dict):
        lines = lines.get("lines") if isinstance(lines.get("lines"), dict) else None
    if isinstance(lines, dict):
        ru = lines.get("ru")
        if isinstance(ru, list) and ru:
            return str(ru[0])
        if isinstance(ru, str) and ru:
            return ru
        en = lines.get("en")
        if isinstance(en, list) and en:
            return str(en[0])
        if isinstance(en, str) and en:
            return en
    raw = item.get("name")
    if isinstance(raw, str) and raw:
        return raw
    return str(item.get("id") or fallback)


def load_items_db_cache(path: Path) -> dict[str, str]:
    """Load ``id -> name`` from the items db cache (ids keep their case).

    Accepts both shapes written by sync: ``{id: {"name": ...}}`` and the
    legacy ``{id: "name"}`` mapping.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, str] = {}
    for k, v in data.items():
        if isinstance(v, dict):
            out[str(k)] = str(v.get("name") or k)
        elif isinstance(v, str):
            out[str(k)] = v
    return out


def load_items_db_full(path: Path) -> dict[str, dict[str, Any]]:
    """Load the full ``id -> {name, category, icon_url}`` mapping."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
    except (OSError, json.JSONDecodeError):
        return {}


def icon_url_for(item_id: str, category_path: str = "") -> str:
    """Icon URL: ``global/icons/<category>/<subcat>/<id>.png`` (case-sensitive id).

    No default ``amulet`` folder — artefact icons live under
    ``global/icons/artefact/{sub_category}/{item_id}.png`` and the exact path is
    taken from the synced GitHub tree (see ``utils.notify_card.icon_url_for``).
    """
    return _notify_icon_url_for(item_id, category_path)


def get_icon_url(item_id: str, category_path: str = "") -> str:
    """Public helper: build the raw icon URL for an item id (never lower-cased)."""
    return icon_url_for(item_id, category_path)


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
