"""The waiting marker never writes, or keeps, a queue time before the epoch: the seeks start at 0 (the vetted function takes 0 and up).

Each store's marker is asserted at the statement it sends: the row clocks are clamped to 0, and a stored numeric clock below 0 counts as no clock, so the
row's clock is rewritten.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.asyncio


async def test_arango_clamps_the_row_clock_and_replaces_a_negative_stored_one() -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock(return_value=[1])
    assert await provider.mark_waiting_records("org-1", [("a", -5.0), ("b", 7.0)]) == 1
    query, bind = provider.http_client.execute_aql.await_args.args[:2]
    assert [row["clock"] for row in bind["rows"]] == [0.0, 7.0]
    assert "d.queuedAtTimestamp >= 0" in query


async def test_neo4j_clamps_the_row_clock_and_replaces_a_negative_stored_one() -> None:
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.validator = MagicMock()
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[{"written": 1}])
    assert await provider.mark_waiting_records("org-1", [("a", -5.0), ("b", 7.0)]) == 1
    query = provider.client.execute_query.await_args.args[0]
    params = provider.client.execute_query.await_args.kwargs["parameters"]
    assert [row["clock"] for row in params["rows"]] == [0.0, 7.0]
    assert "r.queuedAtTimestamp >= 0" in query


async def test_postgres_clamps_the_row_clock_and_replaces_a_negative_stored_one() -> None:
    from app.services.graph_db.postgres import records

    sent: dict = {}

    async def q(fn, *_a, **_k):  # noqa: ANN202
        tx = MagicMock()

        async def fetch(sql, *args):  # noqa: ANN202
            sent["sql"], sent["args"] = sql, args
            return [{"id": "a"}]

        tx.fetch = fetch
        return await fn(tx)

    provider = MagicMock()
    provider._q = q
    records._VALIDATOR = MagicMock()
    mixin = records.RecordsMixin
    from app.core.org_context import for_org

    with for_org("org-1", job="t"):
        assert await mixin.mark_waiting_records(provider, "org-1", [("a", -5.0), ("b", 7.0)]) == 1
    assert sent["args"][2] == [0, 7]
    assert "< 0" in sent["sql"]
