"""Stalzone API client: secret auth, fatal 401, items-db sync via Git Trees."""

from __future__ import annotations

import json
from typing import Any

import pytest

from api.client import (
    GITHUB_TREE_API,
    ITEMS_DB_RAW_BASE,
    StalzoneClient,
    TokenInvalidError,
    _extract_item_name,
)
from config.settings import Settings


class FakeResp:
    def __init__(self, status: int = 200, body: Any = None, headers: dict[str, str] | None = None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def __aenter__(self) -> FakeResp:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def json(self, content_type: Any = "application/json") -> Any:
        return self._body

    async def read(self) -> bytes:
        if isinstance(self._body, (bytes, bytearray)):
            return bytes(self._body)
        return b"not-a-zip"

    def raise_for_status(self) -> None:
        if self.status >= 400:
            import aiohttp

            raise aiohttp.ClientResponseError(
                request_info=__import__("aiohttp").RequestInfo(
                    url=__import__("yarl").URL("https://example.com"),
                    method="GET",
                    headers={},
                    real_url=__import__("yarl").URL("https://example.com"),
                ),
                history=(),
                status=self.status,
                message="err",
            )


class FakeSession:
    """Minimal aiohttp-session stand-in recording requests."""

    def __init__(self, get_seq: list[FakeResp], post_resp: FakeResp | None = None) -> None:
        self._get_seq = list(get_seq)
        self._post_resp = post_resp
        self.get_calls: list[dict[str, Any]] = []
        self.post_calls: list[dict[str, Any]] = []

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: Any = None):
        self.get_calls.append({"url": url, "params": params, "headers": headers})
        # The cold-start ZIP archive probe always fails in tests so the
        # sync falls back to deterministic per-file blob downloads.
        from api.client import ITEMS_DB_ZIP_URL

        if url == ITEMS_DB_ZIP_URL:
            return FakeResp(404)
        resp = self._get_seq.pop(0) if self._get_seq else FakeResp(500)
        return resp

    def post(self, url: str, data: Any = None, headers: Any = None, timeout: Any = None):
        self.post_calls.append({"url": url, "data": data, "headers": headers})
        assert self._post_resp is not None
        return self._post_resp


def make_settings(**kw: Any) -> Settings:
    base = {"_env_file": None, "client_id": "cid", "client_secret": "csecret"}
    base.update(kw)
    return Settings(**base)


class TestSecretAuth:
    async def test_secret_headers_no_token_request(self) -> None:
        s = make_settings(auth_method="secret")
        session = FakeSession([FakeResp(200, {"lots": []})])
        client = StalzoneClient(s, session)  # type: ignore[arg-type]
        await client.get_lots("KVUn")
        assert session.post_calls == []  # no OAuth token fetch
        sent = session.get_calls[0]["headers"]
        assert sent["Client-Id"] == "cid"
        assert sent["Client-Secret"] == "csecret"
        assert "Authorization" not in sent

    async def test_token_mode_uses_oauth_with_empty_scope(self) -> None:
        s = make_settings(auth_method="token")
        token_resp = FakeResp(200, {"access_token": "tok123", "expires_in": 3600})
        session = FakeSession([FakeResp(200, {"lots": []})], post_resp=token_resp)
        client = StalzoneClient(s, session)  # type: ignore[arg-type]
        await client.get_lots("KVUn")
        assert session.post_calls[0]["data"]["scope"] == ""
        assert session.post_calls[0]["data"]["grant_type"] == "client_credentials"
        assert session.get_calls[0]["headers"]["Authorization"] == "Bearer tok123"

    async def test_fatal_401_raises_token_invalid(self) -> None:
        s = make_settings()
        session = FakeSession([FakeResp(401), FakeResp(200, {"lots": []})])
        client = StalzoneClient(s, session)  # type: ignore[arg-type]
        with pytest.raises(TokenInvalidError):
            await client.get_lots("KVUn")
        # exactly one request: no refetch/retry on 401
        assert len(session.get_calls) == 1

    async def test_429_backoff_then_success(self) -> None:
        s = make_settings(api_max_retries=3)
        session = FakeSession(
            [FakeResp(429, headers={"Retry-After": "0"}), FakeResp(200, {"lots": [{"id": 1}]})]
        )
        client = StalzoneClient(s, session)  # type: ignore[arg-type]
        lots = await client.get_lots("KVUn")
        assert lots.lots == [{"id": 1}]
        assert len(session.get_calls) == 2


class TestEndpointsAndParsing:
    async def test_region_prefixed_case_sensitive_paths(self) -> None:
        s = make_settings(region="RU")
        session = FakeSession([FakeResp(200, []), FakeResp(200, [])])
        client = StalzoneClient(s, session)  # type: ignore[arg-type]
        await client.get_lots("KVUn")
        await client.get_history("M14Compensator")
        assert session.get_calls[0]["url"].endswith("/RU/auction/KVUn/lots")
        assert session.get_calls[1]["url"].endswith("/RU/auction/M14Compensator/history")

    async def test_wrapped_payload_parsing(self) -> None:
        s = make_settings()
        session = FakeSession(
            [
                FakeResp(200, {"data": [{"lot_id": 1}]}),
                FakeResp(200, {"prices": [{"price": 10}]}),
            ]
        )
        client = StalzoneClient(s, session)  # type: ignore[arg-type]
        assert (await client.get_lots("x")).lots == [{"lot_id": 1}]
        assert await client.get_history("x") == [{"price": 10}]


class TestItemsDbSync:
    async def test_sync_parses_tree_and_preserves_case(self, tmp_path: Any) -> None:
        s = make_settings()
        tree = {
            "tree": [
                {"path": "ru/items/amulet/normal/KVUn.json", "type": "blob", "sha": "aaa"},
                {"path": "ru/items/consumable/food/Water.json", "type": "blob", "sha": "bbb"},
                {
                    "path": "global/icons/artefact/biochemical/KVUn.png",
                    "type": "blob",
                    "sha": "ccc",
                },
                {"path": "README.md", "type": "blob", "sha": "ddd"},
            ]
        }
        item_a = {"name": {"lines": {"ru": "Amulet Kun", "en": "Kun amulet"}}}
        item_b = {"name": {"lines": {"en": "Water"}}}
        session = FakeSession(
            [
                FakeResp(200, tree),
                FakeResp(200, item_a),
                FakeResp(200, item_b),
            ]
        )
        client = StalzoneClient(s, session)  # type: ignore[arg-type]
        dest = tmp_path / "items_db.json"
        sha_file = tmp_path / "sha.json"
        result = await client.sync_items_db(dest, sha_cache_path=sha_file)
        assert isinstance(result, tuple)
        count, new_ids = result
        assert count == 2
        assert sorted(new_ids) == ["KVUn", "Water"]
        db = json.loads(dest.read_text(encoding="utf-8"))
        assert "KVUn" in db and "Water" in db  # case preserved
        assert db["KVUn"]["name"] == "Amulet Kun"  # ru preferred
        assert db["Water"]["name"] == "Water"  # en fallback
        assert db["KVUn"]["category"] == "amulet/normal"
        # exact repo-relative artefact icon path is preserved in items_db
        assert db["KVUn"]["icon_path"] == "global/icons/artefact/biochemical/KVUn.png"
        assert (
            db["KVUn"]["icon_url"]
            == f"{ITEMS_DB_RAW_BASE}/global/icons/artefact/biochemical/KVUn.png"
        )
        assert session.get_calls[0]["url"] == GITHUB_TREE_API

    async def test_second_sync_skips_unchanged_sha(self, tmp_path: Any) -> None:
        s = make_settings()
        tree = {
            "tree": [{"path": "ru/items/amulet/normal/KVUn.json", "type": "blob", "sha": "aaa"}]
        }
        item = {"name": {"lines": {"ru": "A"}}}
        dest = tmp_path / "items_db.json"
        sha_file = tmp_path / "sha.json"
        session1 = FakeSession([FakeResp(200, tree), FakeResp(200, item)])
        client = StalzoneClient(s, session1)  # type: ignore[arg-type]
        count1, new1 = await client.sync_items_db(dest, sha_cache_path=sha_file)
        assert count1 == 1 and new1 == ["KVUn"]
        # second run: only the tree request, blob download skipped
        session2 = FakeSession([FakeResp(200, tree)])
        client2 = StalzoneClient(s, session2)  # type: ignore[arg-type]
        count2, new2 = await client2.sync_items_db(dest, sha_cache_path=sha_file)
        assert count2 == 1
        assert new2 == []  # no new items on an unchanged tree
        assert len(session2.get_calls) == 1

    async def test_github_failure_falls_back_to_local(self, tmp_path: Any) -> None:
        s = make_settings()
        dest = tmp_path / "items_db.json"
        dest.write_text(json.dumps({"OldItem": {"name": "old"}}), encoding="utf-8")
        session = FakeSession([FakeResp(403)])
        client = StalzoneClient(s, session)  # type: ignore[arg-type]
        count, new_ids = await client.sync_items_db(dest, sha_cache_path=tmp_path / "sha.json")
        assert count == 1
        assert new_ids == []
        assert json.loads(dest.read_text(encoding="utf-8")) == {"OldItem": {"name": "old"}}


def test_extract_item_name_fallbacks() -> None:
    assert _extract_item_name({"name": {"lines": {"ru": "R", "en": "E"}}}) == "R"
    assert _extract_item_name({"name": {"lines": {"en": "E"}}}) == "E"
    assert _extract_item_name({}, fallback="IDx") == "IDx"


class TestItemIconResolution:
    """Icon paths from the GitHub tree are matched case-insensitively:
    Stalzone API ids like ``Y5VW`` must resolve to repo files like
    ``global/icons/artefact/biochemical/y5vw.png``."""

    async def test_lowercase_tree_file_matches_uppercase_item_id(self, tmp_path: Any) -> None:
        s = make_settings()
        tree = {
            "tree": [
                {"path": "ru/items/artefact/biochemical/Y5VW.json", "type": "blob", "sha": "a1"},
                {"path": "global/icons/artefact/biochemical/y5vw.png", "type": "blob", "sha": "b2"},
            ]
        }
        item = {"name": {"lines": {"ru": "Солнце"}}}
        session = FakeSession([FakeResp(200, tree), FakeResp(200, item)])
        client = StalzoneClient(s, session)  # type: ignore[arg-type]
        dest = tmp_path / "items_db.json"
        count, new_ids = await client.sync_items_db(dest, sha_cache_path=tmp_path / "sha.json")
        assert count == 1 and new_ids == ["Y5VW"]
        db = json.loads(dest.read_text(encoding="utf-8"))
        # original API casing is preserved for the item key...
        assert db["Y5VW"]["name"] == "Солнце"
        # ...while the icon path is resolved ignoring the file-name case
        assert db["Y5VW"]["icon_path"] == "global/icons/artefact/biochemical/y5vw.png"
        assert (
            db["Y5VW"]["icon_url"]
            == f"{ITEMS_DB_RAW_BASE}/global/icons/artefact/biochemical/y5vw.png"
        )

    def test_build_artefact_icon_map_is_case_insensitive(self) -> None:
        tree = {
            "tree": [
                {"path": "global/icons/artefact/thermal/mOrOz.png", "type": "blob"},
                {"path": "global/icons/artefact/gravity/RN1Z.png", "type": "blob"},
                {"path": "global/icons/amulet/legacy.png", "type": "blob"},
            ]
        }
        mapping = StalzoneClient.build_artefact_icon_map(tree["tree"])
        keys = {k.lower(): v for k, v in mapping.items()}
        assert keys["moroz"] == "global/icons/artefact/thermal/mOrOz.png"
        assert keys["rn1z"] == "global/icons/artefact/gravity/RN1Z.png"
        assert all(not v.startswith("ru/icons/") for v in mapping.values())
        assert all(not v.startswith("global/icons/amulet/") for v in mapping.values())


def test_build_items_from_zip_rejects_oversized_uncompressed_entry() -> None:
    import io
    import zipfile

    import pytest

    from api.client import StalzoneClient
    from config.settings import Settings

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("repo-main/ru/items/artefact/bio/KVUn.json", "x" * (21 * 1024 * 1024))
    s = Settings(_env_file=None, database_url="sqlite+aiosqlite:///:memory:")
    client = StalzoneClient(s, None)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="uncompressed size exceeds limit"):
        client._build_items_from_zip(buf.getvalue(), {})


async def test_f34_items_db_sync_zero_updated_logs_warning(tmp_path: Any, caplog: Any) -> None:
    import logging

    s = make_settings()
    tree = {
        "tree": [
            {"path": "ru/items/artefact/thermal/KVUn.json", "type": "blob", "sha": "aaa"},
        ]
    }
    session = FakeSession([FakeResp(200, tree), FakeResp(500)])
    client = StalzoneClient(s, session)  # type: ignore[arg-type]
    dest = tmp_path / "items_db.json"
    with caplog.at_level(logging.WARNING):
        cnt, new_ids = await client.sync_items_db(dest, sha_cache_path=tmp_path / "sha.json")
    assert (cnt, new_ids) == (0, [])
    assert any(
        "items_db_sync_zero_updated_fallback_local" in rec.getMessage() for rec in caplog.records
    )
