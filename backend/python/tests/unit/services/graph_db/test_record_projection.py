"""``record_projection``: the field list a projected ``get_records_by_record_ids`` reads (sorted, keys left to the store), and
the names it refuses before they reach a query."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import for_org
from app.services.graph_db.interface.graph_db_provider import record_projection


def test_none_reads_every_field_and_a_list_is_sorted_without_the_keys() -> None:
    assert record_projection(None) is None
    assert record_projection(["mimeType", "_key", "recordName", "id", "mimeType", "_id"]) == ("mimeType", "recordName")
    assert record_projection([]) == ()


@pytest.mark.parametrize("name", ["a b", "x}", "doc->>k", "", "1abc", "r.name", "n`", "recordName\n"])
def test_a_name_that_is_not_a_plain_identifier_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="not a record field name"):
        record_projection(["recordName", name])


def _neo4j() -> Any:  # noqa: ANN401
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    p = Neo4jProvider(logging.getLogger("t"), MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=[])
    return p


def _arango() -> Any:  # noqa: ANN401
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    p = ArangoHTTPProvider(logging.getLogger("t"), MagicMock())
    p.execute_query = AsyncMock(return_value=[])  # type: ignore[method-assign]
    return p


def _postgres() -> Any:  # noqa: ANN401
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    p = object.__new__(PostgresGraphProvider)
    p.logger = logging.getLogger("t")
    p._q = AsyncMock(return_value=[])  # type: ignore[method-assign]
    return p


STORES = {"neo4j": _neo4j, "arango": _arango, "postgres": _postgres}


def _store_timeout(name: str, provider: Any) -> Any:  # noqa: ANN401
    """The statement limit the store was handed, in seconds."""
    if name == "neo4j":
        return provider.client.execute_query.await_args.kwargs.get("timeout")
    if name == "arango":
        return provider.execute_query.await_args.kwargs.get("timeout_seconds")
    ms = provider._q.await_args.kwargs.get("timeout_ms")
    return None if ms is None else ms / 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(STORES))
async def test_a_bad_field_name_is_refused_even_with_no_ids(name: str) -> None:
    with for_org("org-1", job="t"), pytest.raises(ValueError, match="not a record field name"):
        await STORES[name]().get_records_by_record_ids([], "org-1", raise_on_error=True, fields=["a b"])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(STORES))
async def test_the_timeout_reaches_the_store_statement(name: str) -> None:
    provider = STORES[name]()
    with for_org("org-1", job="t"):
        assert await provider.get_records_by_record_ids(["r1"], "org-1", raise_on_error=True, fields=["recordName"],
                                                        timeout=2.5) == []
    assert _store_timeout(name, provider) == pytest.approx(2.5)
