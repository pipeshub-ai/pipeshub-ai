"""Provider details of the keyset reads that need no store: the ArangoDB statement is forced onto its index, a missing index is said once and looked for again,
and the unscoped Neo4j mapping walk leaves the org index's fallback bookkeeping alone."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.services.graph_db.arango.arango_http_provider import (
    _WAITING_PAGE_FIELDS,
    ArangoHTTPProvider,
)
from app.services.graph_db.neo4j import neo4j_provider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.records import _WAITING_FUNCTION_MAX, RecordsMixin


def _arango(indexes: list[dict]) -> tuple[ArangoHTTPProvider, AsyncMock]:
    provider = ArangoHTTPProvider(logging.getLogger("tests.waiting_page"), MagicMock())
    provider.http_client = MagicMock()
    provider.http_client.get_indexes = AsyncMock(side_effect=lambda collection: list(indexes))
    provider.http_client.execute_aql = AsyncMock(return_value=[{"_key": "r1"}])
    return provider, provider.http_client.execute_aql


async def test_the_statement_is_forced_onto_the_index_found_by_its_definition() -> None:
    provider, execute = _arango([{"type": "persistent", "fields": _WAITING_PAGE_FIELDS, "name": "idx_123", "sparse": False}])
    assert [d["_key"] for d in await provider.get_waiting_record_page("o", "c", "QUEUED", None, 5)] == ["r1"]
    query, bind = execute.await_args.args
    assert "forceIndexHint: true" in query and bind["index"] == "idx_123"
    assert bind["after"] == "" and bind["limit"] == 5 and bind["status"] == "QUEUED"


async def test_a_missing_index_skips_the_scan_is_said_once_looked_for_again_and_hinted_when_it_appears(caplog: pytest.LogCaptureFixture) -> None:
    """Unhinted, the planner reads the status index and sorts every waiting record per page: a scan of a recovery job does not run it."""
    indexes: list[dict] = []
    provider, execute = _arango(indexes)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            with pytest.raises(GraphIndexNotReady):
                await provider.get_waiting_record_page("o", "c", "QUEUED", None, 5)
    assert sum("is not there yet" in r.getMessage() for r in caplog.records) == 1
    execute.assert_not_awaited()
    indexes.append({"type": "persistent", "fields": _WAITING_PAGE_FIELDS, "name": "idx_9"})        # the schema was applied: the next page is hinted
    await provider.get_waiting_record_page("o", "c", "QUEUED", None, 5)
    assert "forceIndexHint: true" in execute.await_args.args[0]


async def test_the_mapping_page_of_an_org_skips_the_scan_while_its_index_is_missing() -> None:
    provider, execute = _arango([])
    with pytest.raises(GraphIndexNotReady):
        await provider.get_virtual_record_mappings_page("o", None, 5)
    execute.assert_not_awaited()


async def test_the_unscoped_mapping_walk_does_not_clear_the_org_indexs_missing_flag() -> None:
    provider = Neo4jProvider(logger=logging.getLogger("tests.waiting_page"), config_service=MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[])
    provider._hint_indexes_missing.add(neo4j_provider._MAPPING_PAGE_INDEX)
    assert await provider.get_virtual_record_mappings_page(None, "", 10) == []
    assert neo4j_provider._MAPPING_PAGE_INDEX in provider._hint_indexes_missing, "the org index is still missing: its warning must not be reset by another read"


class _IndexHintRefused(Exception):
    """What the ArangoDB client raises when the server refuses a forced index hint (error 1577)."""

    error_num = 1577


async def test_a_refused_hint_forgets_the_remembered_name_and_skips_the_pass_and_the_rebuilt_index_is_found_again() -> None:
    indexes = [{"type": "persistent", "fields": _WAITING_PAGE_FIELDS, "name": "records_waiting_page"}]
    provider, execute = _arango(indexes)
    await provider.get_waiting_record_page("o", "c", "QUEUED", None, 5)
    assert execute.await_args.args[1]["index"] == "records_waiting_page"
    execute.side_effect = _IndexHintRefused("could not use index hint to serve query")           # dropped: the server refuses the name
    with pytest.raises(GraphIndexNotReady):
        await provider.get_waiting_record_page("o", "c", "QUEUED", None, 5)
    indexes[:] = [{"type": "persistent", "fields": _WAITING_PAGE_FIELDS, "name": "idx_rebuilt_under_a_new_name"}]
    execute.side_effect = None
    await provider.get_waiting_record_page("o", "c", "QUEUED", None, 5)
    assert execute.await_args.args[1]["index"] == "idx_rebuilt_under_a_new_name"


async def test_the_mapping_page_forgets_a_refused_name_too_and_any_other_error_is_a_failed_read() -> None:
    from app.exceptions.graph_db_exceptions import GraphQueryError

    indexes = [{"type": "persistent", "fields": ["orgId", "_key"], "name": "mapping_org_key"}]
    provider, execute = _arango(indexes)
    execute.side_effect = _IndexHintRefused("could not use index hint")
    with pytest.raises(GraphIndexNotReady):
        await provider.get_virtual_record_mappings_page("o", None, 5)
    execute.side_effect = ConnectionError("down")
    with pytest.raises(GraphQueryError) as raised:
        await provider.get_virtual_record_mappings_page("o", None, 5)
    assert not isinstance(raised.value, GraphIndexNotReady)


def test_the_indexes_are_created_with_fixed_names() -> None:
    from app.services.graph_db.arango import arango_http_provider as a

    assert (a._WAITING_PAGE_INDEX_NAME, a._MAPPING_ORG_KEY_INDEX_NAME) == ("records_waiting_page", "mapping_org_key")
    source = open(a.__file__).read()
    assert "name=_WAITING_PAGE_INDEX_NAME" in source and "name=_MAPPING_ORG_KEY_INDEX_NAME" in source


# ---- PostgreSQL: a chunk that ends on a cursor the function refuses --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_postgres_page_finishes_with_the_plain_statement_when_a_chunk_ends_on_an_id_the_function_refuses() -> None:
    """A page larger than the function's 1,000 rows is several calls, each after the last id of the one before. An id longer than 200 characters is refused
    as a cursor; the rest of the page is then read by the plain statement instead of failing the walk."""
    long_id = "k" * 201
    calls: list[tuple[str, str, int]] = []

    class _Tx:
        async def execute(self, sql: str, *args: object) -> str:      # the read runs with sorting off for its transaction
            return "SET"

        async def fetch(self, sql: str, *args: object) -> list[dict]:
            if "records_waiting_page" in sql:
                connector, status, after, take = args
                assert len(after) <= 200, "the function was given a cursor it refuses"
                calls.append(("function", after, take))
                return [{"id": f"{i:05d}" if i < take - 1 else long_id, "doc": {"id": "x"}} for i in range(take)]
            calls.append(("plain", args[3], args[4]))
            return [{"id": "zzz", "doc": {"id": "zzz"}}]

    provider = RecordsMixin.__new__(RecordsMixin)

    async def _q(fn, _tx, **_kw) -> list:
        return await fn(_Tx())

    provider._q = _q  # type: ignore[method-assign]
    with patch("app.services.graph_db.postgres.records.current_org_id", return_value="org"):
        page = await provider.get_waiting_record_page("org", "c1", "QUEUED", None, _WAITING_FUNCTION_MAX + 5)
    assert calls == [("function", "", _WAITING_FUNCTION_MAX), ("plain", long_id, 5)]
    assert len(page) == _WAITING_FUNCTION_MAX + 1
