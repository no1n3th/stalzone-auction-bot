"""Stalzone API client: secret auth headers, fatal 401, retry/backoff on 429/5xx."""

from __future__ import annotations

import asyncio

import pytest

from api.client import (
    StalzoneClient,
    TokenInvalidError,
    load_items_db_cache,
)
from config.settings import Settings
from utils.circuit_breaker import CircuitBreaker
from utils.rate_limiter import TokenBucket


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}

    async def json(self, **kw):
        return self._payload

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"http {self.status}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Scriptable fake: queue of responses for post/get."""

    def __init__(self):
        self.posts: list[FakeResponse] = []
        self.gets: list[FakeResponse] = []
        self.post_calls = 0
        self.get_calls = 0

    def post(self, *a, **kw):
        self.post_calls += 1
        return self.posts.pop(0)

    def get(self, *a, **kw):
        self.get_calls += 1
        return self.gets.pop(0)


def make_client(session, **over) -> StalzoneClient:
    settings = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        client_id="id",
        client_secret="secret",
        api_max_retries=2,
        **over,
    )
    return StalzoneClient(settings, session)


class TestSecretAuth:
    async def test_no_token_post_in_secret_mode(self):
        s = FakeSession()
        s.gets = [FakeResponse(200, {"lots": []})]
        client = make_client(s)
        await client.get_lots("y5vw")
        assert s.post_calls == 0  # secret auth never fetches oauth tokens

    async def test_client_id_secret_headers(self):
        s = FakeSession()
        captured = {}

        def get(url, params=None, headers=None, timeout=None):
            captured.update(headers or {})
            return FakeResponse(200, {"lots": []})

        s.get = get
        client = make_client(s)
        await client.get_lots("Y5Vw")
        assert captured["Client-Id"] == "id"
        assert captured["Client-Secret"] == "secret"
        assert "Authorization" not in captured

    async def test_401_is_fatal_token_invalid(self):
        s = FakeSession()
        s.gets = [FakeResponse(401, {})]
        client = make_client(s)
        with pytest.raises(TokenInvalidError):
            await client.get_lots("y5vw")
        assert s.get_calls == 1  # no refetch/retry on 401


class TestGetJson:
    async def test_success(self):
        s = FakeSession()
        s.gets = [FakeResponse(200, {"lots": [{"id": "1"}]})]
        client = make_client(s)
        lots = await client.get_lots("y5vw")
        assert lots == [{"id": "1"}]

    async def test_token_mode_bearer_fallback(self):
        s = FakeSession()
        s.posts = [FakeResponse(200, {"access_token": "tok123", "expires_in": 3600})]
        captured = {}

        def get(url, params=None, headers=None, timeout=None):
            captured.update(headers or {})
            return FakeResponse(200, {"lots": []})

        s.get = get
        client = make_client(s, auth_method="token")
        await client.get_lots("y5vw")
        assert captured["Authorization"] == "Bearer tok123"
        assert s.post_calls == 1

    async def test_429_retry_after(self, monkeypatch):
        sleeps: list[float] = []

        async def fake_sleep(sec):
            sleeps.append(sec)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        s = FakeSession()
        s.gets = [
            FakeResponse(429, {}, headers={"Retry-After": "1"}),
            FakeResponse(200, {"lots": []}),
        ]
        client = make_client(s)
        await client.get_lots("y5vw")
        assert sleeps and sleeps[0] == 1.0

    async def test_5xx_retries(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMockSleep())
        s = FakeSession()
        s.gets = [FakeResponse(500, {}), FakeResponse(500, {}), FakeResponse(200, {"lots": []})]
        client = make_client(s)
        lots = await client.get_lots("y5vw")
        assert lots == []
        assert s.get_calls == 3

    async def test_5xx_exhausted(self, monkeypatch):
        monkeypatch.setattr(asyncio, "sleep", AsyncMockSleep())
        s = FakeSession()
        s.gets = [FakeResponse(500, {})] * 4
        client = make_client(s)
        with pytest.raises(RuntimeError):
            await client.get_lots("y5vw")

    async def test_circuit_breaker_open(self):
        s = FakeSession()
        breaker = CircuitBreaker("t", failure_threshold=1)
        breaker.on_failure()
        assert not breaker.allow()
        settings = Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            client_id="i",
            client_secret="s",
        )
        client = StalzoneClient(settings, s, breaker=breaker)
        with pytest.raises(RuntimeError, match="circuit"):
            await client.get_lots("y5vw")

    async def test_rate_limiter_headers_sync(self):
        s = FakeSession()
        s.gets = [
            FakeResponse(
                200, {"lots": []}, headers={"x-ratelimit-remaining": "10", "x-ratelimit-reset": ""}
            )
        ]
        limiter = TokenBucket(capacity=400, refill_rate=6.0)
        settings = Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            client_id="i",
            client_secret="s",
        )
        client = StalzoneClient(settings, s, rate_limiter=limiter)
        await client.get_lots("y5vw")
        await limiter.update_from_headers({"x-ratelimit-remaining": "10"})
        assert limiter.available <= 10.1
        assert limiter.refill_rate < 6.0

    async def test_history_endpoint(self):
        s = FakeSession()
        s.gets = [FakeResponse(200, {"prices": [{"price": 100}]})]
        client = make_client(s)
        history = await client.get_history("y5vw")
        assert history == [{"price": 100}]

    async def test_limit_capped_200(self):
        s = FakeSession()
        s.gets = [FakeResponse(200, {"lots": []})]
        client = make_client(s)
        await client.get_lots("y5vw", limit=9999)
        assert client.settings.scan_limit == 200


class AsyncMockSleep:
    async def __call__(self, sec):
        return None


class TestItemsDbCache:
    def test_load_cache(self, tmp_path):
        import json

        p = tmp_path / "items.json"
        p.write_text(json.dumps({"a1": {"name": "Item A"}}))
        assert load_items_db_cache(p) == {"a1": "Item A"}

    def test_load_missing(self, tmp_path):
        assert load_items_db_cache(tmp_path / "none.json") == {}

    def test_load_broken(self, tmp_path):
        p = tmp_path / "broken.json"
        p.write_text("{not json")
        assert load_items_db_cache(p) == {}


async def test_client_raises_on_unexpected_payload_shape() -> None:
    import pytest

    from api.client import StalzoneClient
    from config.settings import Settings
    from metrics.metrics import MetricsCollector

    class FakeResp:
        status = 200

        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            pass

        async def json(self):
            return {"error": "maintenance"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeSession:
        def get(self, *_a, **_kw):
            return FakeResp()

    m = MetricsCollector(enabled=False)
    s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:")
    c = StalzoneClient(s, FakeSession(), metrics=m)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="unexpected payload shape"):
        await c.get_lots("y5vw")
    assert m.get("api_payload_unexpected") == 1


async def test_get_lots_passes_additional_true_and_smoke_check(monkeypatch) -> None:
    captured_params: dict[str, object] = {}

    class SpySession:
        def get(self, url, params=None, headers=None, timeout=None):
            captured_params.update(params or {})
            return FakeResponse(
                200,
                {
                    "total": 1,
                    "lots": [
                        {
                            "itemId": "y5vw",
                            "buyoutPrice": 1000,
                            "additional": {"qlt": 4, "ptn": 0},
                        }
                    ],
                },
            )

    client = make_client(SpySession())
    lots = await client.get_lots("y5vw", limit=10)
    assert captured_params["additional"] == "true"
    assert lots[0]["additional"]["qlt"] == 4

    from scripts import smoke_api

    class FakeClientSession:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return SpySession()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setenv("API_DEMO_MODE", "true")
    monkeypatch.setattr(smoke_api.aiohttp, "ClientSession", FakeClientSession)
    rc = await smoke_api._run("y5vw")
    assert rc == 0


async def test_client_total_deadline_raises_timeout_error() -> None:
    from api.client import ApiCallTimeoutError

    class SlowSession:
        def get(self, *_a, **_kw):
            class _R:
                async def __aenter__(self):
                    await asyncio.sleep(0.3)
                    return FakeResponse(200, {"lots": []})

                async def __aexit__(self, *a):
                    return False

            return _R()

    breaker = CircuitBreaker("dl_test", failure_threshold=1)
    s = Settings(
        _env_file=None,
        database_url="[REDACTED]",
        client_id="i",
        client_secret="[REDACTED]",
        api_timeout_sec=0.08,
        api_max_retries=2,
    )
    c = StalzoneClient(s, SlowSession(), breaker=breaker)  # type: ignore[arg-type]
    with pytest.raises(ApiCallTimeoutError) as ei:
        await c._get_json("/RU/auction/y5vw/lots", total_timeout_sec=0.12)
    assert isinstance(ei.value, TimeoutError) and not isinstance(ei.value, asyncio.CancelledError)
    assert breaker.state.name == "OPEN"
