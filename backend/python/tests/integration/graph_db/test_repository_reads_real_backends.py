"""What a code edge build reads of one repository costs that repository, on real Neo4j and ArangoDB (NEO4J_IT_URI / ARANGO_IT_URL).

Neo4j uses a composite index only for a statement that says something of each of its properties, and ArangoDB's optimizer took the index on
the record type: each of these reads went through the whole organisation, or every symbol of the store, for one repository. The statements the
code sends are recorded and profiled. The PostgreSQL twin is ``postgres/test_repository_reads.py``.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from tests.integration.graph_db.repository_reads_contract import (
    BLOCKS,
    READS,
    RECORDS,
    World,
    nothing_of_a_repository_that_has_none,
    write,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]
logger = logging.getLogger("repository-reads-it")
ARANGO_DB = "code_graph_it"


@pytest.fixture(params=["neo4j", "arango"])
async def stored(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[str, Any, World]]:
    try:
        graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    world = World()
    foreign_record, foreign_block = world.foreign()
    rows = {RECORDS: [*world.records(), foreign_record], BLOCKS: [*world.symbols(), foreign_block]}
    for collection, docs in rows.items():
        await write(graph, docs, collection)
    if request.param == "neo4j":
        await graph.client.execute_query("CALL db.awaitIndexes(120)")
    try:
        yield request.param, graph, world
    finally:
        for collection, docs in rows.items():
            for start in range(0, len(docs), 500):
                await graph.delete_nodes([doc["id"] for doc in docs[start:start + 500]], collection)
        await graph.disconnect()


async def test_a_repository_with_nothing_reads_as_empty(stored: tuple[str, Any, World]) -> None:
    _, graph, world = stored
    await nothing_of_a_repository_that_has_none(graph, world)


@pytest.mark.parametrize("read", READS)
async def test_the_read_answers_and_costs_the_repository_not_the_organisation(
    stored: tuple[str, Any, World], monkeypatch: pytest.MonkeyPatch, read: str,
) -> None:
    backend, graph, world = stored
    sent: list[tuple[str, dict]] = []
    owner, name = (graph.client, "execute_query") if backend == "neo4j" else (graph.http_client, "execute_aql")
    execute = getattr(owner, name)

    async def recording(query: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        sent.append((query, dict(kwargs.get("parameters") or kwargs.get("bind_vars") or (args[0] if args else None) or {})))
        return await execute(query, *args, **kwargs)

    monkeypatch.setattr(owner, name, recording)
    await READS[read](graph, world)
    monkeypatch.setattr(owner, name, execute)

    # Neo4j is asked once per process whether an index is online before a page is hinted.
    sent = [(query, parameters) for query, parameters in sent if not query.startswith("SHOW INDEXES")]
    assert sent, "the read asked the store"
    for query, parameters in sent:
        read_rows = await (_neo4j_rows(graph, query, parameters) if backend == "neo4j" else _arango_rows(graph, query, parameters))
        # The repository holds 44 records and 40 symbols, the neighbour 2,000 of each.
        assert read_rows <= 44, f"{read_rows} rows read by {query}"
        # The rows alone do not pin the hint: with the statistics of the day the planner may find the index by itself, and with those of
        # another day it reads the whole store. File paths are read by their ids, for which Neo4j has the unique index.
        if backend == "arango":
            assert "indexHint" in query, query
        elif read != "file paths" and "Block" in query or "recordGroupId" in query:
            assert "USING INDEX SEEK" in query, query


async def _neo4j_rows(graph: Any, query: str, parameters: dict) -> int:  # noqa: ANN401
    """The most rows any operator of the plan produced: a scan of a label or of the organisation shows here, however few are kept."""
    async with graph.client.driver.session() as session:
        result = await session.run("PROFILE " + query, parameters)
        _ = [row async for row in result]
        profile = (await result.consume()).profile

    def most(node: dict) -> int:
        return max([node.get("rows", 0), *(most(child) for child in node.get("children", []))])

    return most(profile)


async def _arango_rows(graph: Any, query: str, parameters: dict) -> int:  # noqa: ANN401
    client = graph.http_client
    session = await client._get_session()
    body = {"query": query, "bindVars": parameters, "batchSize": 5000}
    async with session.post(f"{client.base_url}/_db/{client.database}/_api/cursor", json=body) as response:
        stats = (await response.json())["extra"]["stats"]
    return stats["scannedIndex"] + stats["scannedFull"]
