"""The numbers a store's statement sizes are derived from: a read that fails is logged and retried, not cached.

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
    assert [r.__dict__.get("op") for r in failed] == ["transaction_memory_cap"]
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
    client.base_url, client.logger, client.database = "http://x", log, "es"

    s = MagicMock()
    s.get.return_value = _Response(status, body)

    async def session() -> MagicMock:
        return s

    client._get_session = session  # type: ignore[method-assign]
    client._session = s  # type: ignore[attr-defined]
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
    # through the application's database: its own login has no access to _system
    assert client._session.get.call_args.args[0] == "http://x/_db/es/_admin/statistics"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_postgres_and_arango_log_one_step_failed_when_their_sizing_read_fails(caplog: pytest.LogCaptureFixture) -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.postgres.codegraph import CodeGraphMixin

    class Boom:
        async def physical_memory_bytes(self) -> int:
            raise RuntimeError("connection reset")

    arango = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    arango.logger, arango.http_client = logging.getLogger("derivation-fallbacks"), Boom()  # type: ignore[assignment]

    postgres = CodeGraphMixin.__new__(CodeGraphMixin)
    postgres.logger = logging.getLogger("derivation-fallbacks")  # type: ignore[attr-defined]

    async def failing_q(*_a: object, **_k: object) -> None:
        raise RuntimeError("connection reset")

    postgres._q = failing_q  # type: ignore[method-assign,attr-defined]
    with caplog.at_level(logging.DEBUG):
        assert await arango._uncounted_chunk_size() > 0
        assert await postgres._uncounted_chunk_size() > 0
    failed = [r for r in caplog.records if r.getMessage() == "graph.provider.step_failed"]
    assert sorted((r.__dict__.get("op"), r.__dict__.get("step")) for r in failed) == [("_uncounted_chunk_size", "physical_memory"), ("_uncounted_chunk_size", "work_mem")]
    assert all("<message omitted>" in (r.exc_text or "") for r in failed)  # the error text is not logged


@pytest.mark.asyncio
async def test_arango_reads_the_servers_memory_once_and_retries_a_failed_read() -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    class Client:
        def __init__(self, answers: list[object]) -> None:
            self.answers, self.calls = answers, 0

        async def physical_memory_bytes(self) -> int | None:
            self.calls += 1
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer  # type: ignore[return-value]

    log = logging.getLogger("derivation-fallbacks")
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.logger, provider.http_client = log, Client([RuntimeError("x"), 4_000_000_000])  # type: ignore[assignment]
    fixed = await provider._uncounted_chunk_size()  # a failed request: the fallback, and not remembered
    tuned = await provider._uncounted_chunk_size()
    assert tuned != fixed
    for _ in range(5):
        assert await provider._uncounted_chunk_size() == tuned
    assert provider.http_client.calls == 2  # type: ignore[attr-defined]  # once it is known it is never asked again

    silent = ArangoHTTPProvider.__new__(ArangoHTTPProvider)  # a user the server will not report its memory to: asked once, the fallback every time
    silent.logger, silent.http_client = log, Client([None])  # type: ignore[assignment]
    assert [await silent._uncounted_chunk_size() for _ in range(4)] == [fixed] * 4
    assert silent.http_client.calls == 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_both_readers_of_the_transaction_cap_share_one_cache_that_never_keeps_a_failure() -> None:
    """``transaction_memory_cap`` (read by the code graph) and ``_transaction_cap`` (the walk and the chunk) once cached separately: whichever
    ran first on a dropped connection fixed 0 for the other for the provider's life."""
    p = _provider(1)
    assert await p.transaction_memory_cap() == 0  # the first read fails: this call falls back
    assert await p._transaction_cap() == CAP  # and the next one, by either name, reads again
    assert await p.transaction_memory_cap() == CAP
    assert p.client.calls == 2  # type: ignore[attr-defined]  # once it is known, neither asks again


@pytest.mark.asyncio
async def test_a_dated_read_and_the_paged_statement_are_sized_by_their_own_row_estimates() -> None:
    p = _provider(0)
    plain = await p._walk_bounds()
    assert (plain.child_page, plain.paged_page) == (CAP // p._ENUMERATION_ROW_BYTES, None)  # other walks keep their pages
    walk = await p._walk_bounds(p._ENUMERATION_DATED_ROW_BYTES, p._ENUMERATION_PAGE_BYTES)
    assert (walk.child_page, walk.paged_page) == (CAP // p._ENUMERATION_DATED_ROW_BYTES, CAP // p._ENUMERATION_PAGE_BYTES)
    assert (await _provider(0, rows=[])._walk_bounds(page_bytes=p._ENUMERATION_PAGE_BYTES)).paged_page is None  # no cap: the declared page
