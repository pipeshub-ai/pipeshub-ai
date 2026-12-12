"""The records_by_indexing_status gauge's count on a real Neo4j and ArangoDB: every record by indexing status, deleted (trashed) ones too,
``unknown`` for a record without one, read from the status index alone (never a record), so a minute's count stays cheap at a million records.

Both stores count every org's records in one read and ignore the bound org. The database is shared, so counts are compared as a delta
around the seed (backend-matrix runs these files one test at a time). The PostgreSQL provider runs in ``postgres/test_records_by_indexing_status.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections import Counter
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import system
from tests.integration.graph_db.waiting_pages_support import record_doc
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "records_by_indexing_status_it"
RECORDS = CollectionNames.RECORDS.value

logger = logging.getLogger("records-by-indexing-status-it")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[str, IGraphDBProvider]]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        yield request.param, provider


async def _count(provider: IGraphDBProvider) -> Counter[str]:
    with system("record_status_metrics"):
        return Counter(await provider.count_records_by_indexing_status(timeout=30.0))


async def _seed(provider: IGraphDBProvider, cleanup: contextlib.AsyncExitStack, statuses: list[tuple[str | None, bool]]) -> None:
    run = uuid.uuid4().hex[:10]
    docs = []
    for i, (status, deleted) in enumerate(statuses):
        key = f"rec-{run}-{i}"
        doc = {k: v for k, v in record_doc(key, f"org-{run}", f"conn-{run}", status or "").items() if k != "id"}
        if status is None:
            del doc["indexingStatus"]
        docs.append({**doc, "_key": key, **({"isDeleted": True} if deleted else {})})

    async def remove() -> None:
        with contextlib.suppress(Exception):
            await provider.delete_nodes_and_edges([d["_key"] for d in docs], RECORDS)
    cleanup.push_async_callback(remove)
    assert await provider.batch_upsert_nodes(docs, RECORDS)


async def test_every_record_is_counted_by_status_trashed_ones_too(graph: tuple[str, IGraphDBProvider]) -> None:
    _store, provider = graph
    before = await _count(provider)
    async with contextlib.AsyncExitStack() as cleanup:
        await _seed(provider, cleanup, [("COMPLETED", False), ("COMPLETED", True), ("FAILED", False), ("QUEUED", False), (None, False), (None, True)])
        after = await _count(provider)
    after.subtract(before)
    assert +after == Counter({"COMPLETED": 2, "FAILED": 1, "QUEUED": 1, "unknown": 2})


async def test_the_count_reads_the_status_index_and_no_record(graph: tuple[str, IGraphDBProvider], monkeypatch: pytest.MonkeyPatch) -> None:
    store, provider = graph
    async with contextlib.AsyncExitStack() as cleanup:
        await _seed(provider, cleanup, [("COMPLETED", False)] * 50 + [(None, False)] * 5)
        if store == "neo4j":
            ops = await _neo4j_operators(provider, monkeypatch)
            assert "NodeIndexScan" in ops and "NodeCountFromCountStore" in ops, ops
            assert not {"NodeByLabelScan", "AllNodesScan", "Filter"} & set(ops), ops
        else:
            nodes = await _arango_plan(provider, monkeypatch)
            kinds = [n["type"] for n in nodes]
            assert "IndexNode" in kinds and "EnumerateCollectionNode" not in kinds, kinds
            index_node = next(n for n in nodes if n["type"] == "IndexNode")
            assert index_node["indexCoversProjections"] is True, index_node          # answered from the index, no document read
            assert [i["fields"] for i in index_node["indexes"]] == [["indexingStatus"]], index_node


async def _neo4j_operators(provider: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:  # noqa: ANN401
    """The operators of the statement the provider sends (captured at the client), profiled: not a copy of its text."""
    client = provider.client
    sent: list[str] = []
    real = client.execute_query

    async def spy(query: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        sent.append(query)
        return await real(query, *args, **kwargs)

    monkeypatch.setattr(client, "execute_query", spy)
    await _count(provider)
    async with client.driver.session(database=client.database) as session:
        summary = await (await session.run("PROFILE " + sent[-1])).consume()

    def walk(p: dict[str, Any]) -> list[str]:
        return [str(p["operatorType"]).split("@")[0]] + [o for c in p.get("children", []) for o in walk(c)]

    return walk(summary.profile)


async def _arango_plan(provider: Any, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:  # noqa: ANN401
    """The plan nodes of the statement the provider sends (captured at the client), explained."""
    client = provider.http_client
    sent: list[tuple[str, dict[str, Any]]] = []
    real = client.execute_aql

    async def spy(query: str, bind_vars: dict[str, Any] | None = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        sent.append((query, dict(bind_vars or {})))
        return await real(query, bind_vars, *args, **kwargs)

    monkeypatch.setattr(client, "execute_aql", spy)
    await _count(provider)
    query, bind = sent[-1]
    session = await client._get_session()
    async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain", json={"query": query, "bindVars": bind}) as resp:
        return (await resp.json())["plan"]["nodes"]
