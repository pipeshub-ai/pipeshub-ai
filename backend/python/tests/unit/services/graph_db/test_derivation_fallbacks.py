"""The numbers a store's statement sizes are derived from (QA-N1a-48): a read that fails is logged and retried, not cached.

Neo4j's per-transaction cap and ArangoDB's physical memory are read from the server. When the read fails, the statement uses a
fixed, smaller bound for that call (exact, only less tuned); it must not stay on it for the life of the provider, and it must say so.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest
from neo4j.exceptions import ServiceUnavailable

from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient
from app.services.graph_db.common.uncalled_scan import DEFAULT_CHUNK
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

CAP = 199 * 1024 * 1024


class _Client:
    def __init__(self, failures: int, rows: list[dict[str, str]] | None = None) -> None:
        self.failures, self.calls, self.rows = failures, 0, [{"value": "199.00MiB"}] if rows is None else rows

    async def execute_query(self, query: str, *args: object, **kwargs: object) -> list[dict[str, str]]:
        self.calls += 1
        if self.calls <= self.failures:
            raise ServiceUnavailable("connection reset")
        return self.rows


def _provider(failures: int, rows: list[dict[str, str]] | None = None) -> Neo4jProvider:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger, p.client = logging.getLogger("derivation-fallbacks"), _Client(failures, rows)  # type: ignore[assignment]
    return p


@pytest.mark.asyncio
async def test_a_healthy_read_derives_the_chunk_and_is_read_once() -> None:
    p = _provider(0)
    assert await p._uncounted_chunk_size() == CAP // 512
    assert await p._uncounted_chunk_size() == CAP // 512
    assert p.client.calls == 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_one_transient_failure_is_not_cached_for_the_providers_life() -> None:
    p = _provider(1)
    assert await p._uncounted_chunk_size() == DEFAULT_CHUNK  # this call: the declared fallback
    assert await p._uncounted_chunk_size() == CAP // 512  # the next one reads again
    assert (await p._walk_bounds()).child_page == CAP // p._ENUMERATION_ROW_BYTES


@pytest.mark.asyncio
async def test_a_server_that_reports_no_cap_is_remembered() -> None:
    p = _provider(0, rows=[])
    assert await p._uncounted_chunk_size() == DEFAULT_CHUNK
    assert await p._uncounted_chunk_size() == DEFAULT_CHUNK
    assert p.client.calls == 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_failed_read_is_logged_without_the_error_text(caplog: pytest.LogCaptureFixture) -> None:
    p = _provider(10)
    with caplog.at_level(logging.DEBUG):
        assert await p._uncounted_chunk_size() == DEFAULT_CHUNK
    failed = [r for r in caplog.records if r.getMessage() == "graph.provider.failed"]
    assert [r.__dict__.get("op") for r in failed] == ["_transaction_cap"]
    assert "connection reset" not in repr([r.__dict__ for r in failed])


class _Response:
    def __init__(self, status: int, body: dict | None = None) -> None:
        self.status, self._body = status, body or {}

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def json(self) -> dict:
        return self._body


async def _arango(status: int, body: dict | None, log: logging.Logger) -> ArangoHTTPClient:
    client = ArangoHTTPClient.__new__(ArangoHTTPClient)
    client.base_url, client.logger = "http://x", log

    async def session() -> MagicMock:
        s = MagicMock()
        s.get.return_value = _Response(status, body)
        return s

    client._get_session = session  # type: ignore[method-assign]
    return client


@pytest.mark.asyncio
async def test_arango_says_so_when_the_server_will_not_report_its_memory(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        client = await _arango(403, None, logging.getLogger("derivation-fallbacks"))
        assert await client.physical_memory_bytes() is None
    assert any("physical_memory_bytes" in r.getMessage() and "403" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_arango_reads_the_memory_the_server_reports() -> None:
    client = await _arango(200, {"server": {"physicalMemory": 4_000_000_000}}, logging.getLogger("derivation-fallbacks"))
    assert await client.physical_memory_bytes() == 4_000_000_000
