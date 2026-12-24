"""Version times on a real Neo4j and a real ArangoDB: the carry rule on every write path, the API rule, the pending index
and its seek, and the runner (scenarios in ``tests/support/version_time_world.py``; the PostgreSQL leg is
``postgres/test_source_version_time_pg.py``).

Requires the graph stack from deployment/docker-compose/integration/docker-compose.integration.graph-db.yml
(NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from typing import TYPE_CHECKING

import pytest

from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.services.graph_db.version_time_queries import (
    NEO4J_PENDING_INDEX_NAME,
    PENDING_INDEX_NAME,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support import version_time_world as vt

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[object]:
    try:
        provider = await (
            connect_neo4j(vt.logger, monkeypatch) if request.param == "neo4j" else connect_arango(vt.logger, "version_time_it")
        )
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    disconnect = getattr(provider, "disconnect", None)
    if disconnect is not None:
        await disconnect()


@pytest.fixture
async def world(graph: object) -> AsyncIterator[vt.World]:
    run = uuid.uuid4().hex[:10]
    w = await vt.seed(graph, f"org-{run}", f"drive-{run}")
    yield w
    with contextlib.suppress(Exception):
        await vt.cleanup(w)


async def test_carry_on_every_write_path(world: vt.World) -> None:
    await vt.carry_on_every_write_path(world)


async def test_a_connector_without_version_times_writes_no_keys(world: vt.World) -> None:
    await vt.a_reader_that_reads_none_writes_no_keys(world)


async def test_empty_revision_never_carries(world: vt.World) -> None:
    await vt.empty_revision_never_carries(world)


async def test_old_writer_revision_change_reads_pending(world: vt.World) -> None:
    await vt.old_writer_revision_change_reads_pending(world)


async def test_the_api_serves_only_valid_times(world: vt.World) -> None:
    await vt.api_serves_only_valid_times(world)


async def test_the_pending_seek(world: vt.World, graph: object) -> None:
    run = uuid.uuid4().hex[:10]
    other = await vt.seed(graph, world.org_id, f"drive-other-{run}")
    try:
        await vt.pending_seek(world, other)
    finally:
        with contextlib.suppress(Exception):
            await vt.cleanup(other)


async def test_the_runner_drains_a_connector(world: vt.World) -> None:
    await vt.runner_drains_a_connector(world)


async def test_the_pending_seek_reads_its_index_in_order(world: vt.World, graph: object, monkeypatch: pytest.MonkeyPatch) -> None:
    """The seek is an index seek in the index's order: no label scan, no sort of the connector's records."""
    for i in range(50):
        record = world.file(f"s{i}", "r1")
        vt.mark_version_time_pending(record)
        record.source_version_pending_at = i + 1
        await world.write(record)
        await world.write(world.file(f"n{i}", "r1"))
    if hasattr(graph, "http_client"):
        client = graph.http_client
        sent: list[tuple[str, dict]] = []
        real = client.execute_aql

        async def spy(query: str, bind_vars: dict | None = None, *args: object, **kwargs: object) -> object:
            sent.append((query, dict(bind_vars or {})))
            return await real(query, bind_vars, *args, **kwargs)

        monkeypatch.setattr(client, "execute_aql", spy)
        await graph.get_version_time_pending_page(world.connector_id, 20, (30, "zzz"))
        await graph.count_version_time_pending(world.connector_id)
        session = await client._get_session()
        for query, bind in sent:
            async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain", json={"query": query, "bindVars": bind}) as resp:
                nodes = (await resp.json())["plan"]["nodes"]
            kinds = [n["type"] for n in nodes]
            assert "IndexNode" in kinds and "SortNode" not in kinds and "EnumerateCollectionNode" not in kinds, kinds
            assert any(i.get("name") == "records_version_time_pending" for n in nodes for i in n.get("indexes", [])), nodes
    else:
        await _neo4j_cursor_seek_reads_bounded_rows(graph, world, monkeypatch)


SEEK_PLAN_OWED = 200_000


async def _neo4j_cursor_seek_reads_bounded_rows(graph: object, world: vt.World, monkeypatch: pytest.MonkeyPatch) -> None:
    """At 200k owed records, a page from a cursor (at the top, mid-way, on a tie) reads about a page of index entries: each
    statement the provider sends is an ordered index seek with no sort, union or label scan, every operator sees at most a
    page and one row, and the db hits stay within a few per row. Profiled on the statements the provider actually sends."""
    connector = f"plan-{uuid.uuid4().hex[:10]}"
    driver, database = graph.client.driver, graph.client.database
    limit = 20

    async def run(query: str, params: dict) -> object:
        async with driver.session(database=database) as session:
            return await (await session.run(query, params)).consume()

    # Pairs share a marker, so a cursor can stop inside a tie. Keys are padded, so key order is numeric order.
    for start in range(0, SEEK_PLAN_OWED, 10_000):
        await run(
            "UNWIND range($s, $e) AS i CREATE (:Record {id: $c + '-' + right('000000' + toString(i), 7), connectorId: $c, "
            "orgId: $org, sourceVersionPendingAt: 1 + i / 2})",
            {"s": start, "e": min(start + 10_000, SEEK_PLAN_OWED) - 1, "c": connector, "org": world.org_id},
        )
    try:
        sent: list[tuple[str, dict]] = []
        real = graph.client.execute_query

        async def spy(query: str, parameters: dict | None = None, **kwargs: object) -> object:
            if "MATCH (r:Record)" in query:   # the page statements, not the index-state check a background read makes first
                sent.append((query, dict(parameters or {})))
            return await real(query, parameters=parameters, **kwargs)

        monkeypatch.setattr(graph.client, "execute_query", spy)
        top = SEEK_PLAN_OWED - 1
        # At the top, inside a tie (its partner is next), and at a tie's first member (nothing left in it).
        cursors = {"top": (1 + top // 2, f"{connector}-{top:07d}"), "mid-tie": (1 + 100_001 // 2, f"{connector}-{100_001:07d}"),
                   "mid-edge": (1 + 100_000 // 2, f"{connector}-{100_000:07d}")}
        for name, before in cursors.items():
            sent.clear()
            page = await graph.get_version_time_pending_page(connector, limit, before)
            assert len(page) == limit, name
            assert [(d["sourceVersionPendingAt"], d["_key"]) for d in page] == sorted(
                ((d["sourceVersionPendingAt"], d["_key"]) for d in page), reverse=True), name
            assert all((d["sourceVersionPendingAt"], d["_key"]) < before for d in page), name
            assert sent, name
            for query, params in sent:
                summary = await run("PROFILE " + query, params)

                def ops(p: dict) -> list[dict]:
                    return [p, *(o for c in p.get("children", []) for o in ops(c))]

                plan = ops(summary.profile)
                kinds = [str(p["operatorType"]).split("@")[0] for p in plan]
                assert not {"Sort", "Top", "PartialTop", "Union", "Distinct", "Filter", "NodeByLabelScan", "AllNodesScan"} & set(kinds), (name, kinds)
                assert any(k.startswith("NodeIndexSeek") for k in kinds), (name, kinds)
                rows = max(int(p.get("rows", 0)) for p in plan)
                hits = sum(int(p.get("dbHits", 0)) for p in plan)
                assert rows <= limit + 1, (name, kinds, rows)
                assert hits <= 10 * (limit + 1), (name, kinds, hits)
    finally:
        while True:
            summary = await run("MATCH (r:Record) WHERE r.connectorId = $c WITH r LIMIT 10000 DETACH DELETE r", {"c": connector})
            if not summary.counters.nodes_deleted:
                break


async def test_carry_on_move_and_rename_paths(world: vt.World, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        await vt.carry_on_move_and_rename_paths(world)
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


async def test_the_demand_lane_is_read_first(world: vt.World) -> None:
    await vt.demand_lane_is_read_first(world)


async def test_empty_and_null_revisions_settle_once(world: vt.World) -> None:
    await vt.empty_and_null_revisions_settle_once(world)


async def test_drift_is_found_and_read(world: vt.World) -> None:
    await vt.drift_is_found_and_read(world)


async def test_stored_times_are_integers(world: vt.World) -> None:
    await vt.stored_times_are_integers(world)


async def _drop_pending_index(graph: object) -> None:
    if hasattr(graph, "http_client"):
        for index in await graph.http_client.get_indexes("records"):
            if index.get("name") == PENDING_INDEX_NAME:
                await graph.http_client.drop_index(index["id"])
        graph._index_names.clear()
    else:
        await graph.client.execute_query(f"DROP INDEX {NEO4J_PENDING_INDEX_NAME} IF EXISTS")
        graph._index_online.discard(NEO4J_PENDING_INDEX_NAME)


async def test_a_pending_index_that_is_gone_is_built_again_by_the_reads(world: vt.World, graph: object) -> None:
    """The index is built at schema setup only; when that build failed (here: the index is dropped), the version-time reads
    skip their pass (``GraphIndexNotReady``) and ask for the index again, so a later pass reads instead of every pass
    skipping until the next start."""
    record = world.file("gone-index", "r1")
    vt.mark_version_time_pending(record)
    await world.write(record)
    await _drop_pending_index(graph)
    with pytest.raises(GraphIndexNotReady):
        await graph.count_version_time_pending(world.connector_id)
    deadline = time.monotonic() + 120
    while True:
        try:
            assert await graph.count_version_time_pending(world.connector_id) == 1
            assert [r["_key"] for r in await graph.get_version_time_pending_page(world.connector_id, 10)] == [record.id]
            break
        except GraphIndexNotReady:
            assert time.monotonic() < deadline, "the pending index was not built again"
            await asyncio.sleep(0.5)


async def test_an_equivalent_pending_index_under_another_name_serves_the_reads(world: vt.World, graph: object) -> None:
    """An install that already held an index on the pending fields keeps that index's name (a build answers the one there).
    The reads find the index by its definition: they read through it at once, and ask for no other."""
    other = "records_pending_other_name"
    record = world.file("other-name", "r1")
    vt.mark_version_time_pending(record)
    await world.write(record)
    await _drop_pending_index(graph)
    arango = hasattr(graph, "http_client")
    if arango:
        await graph.http_client.ensure_persistent_index("records", ["connectorId", "sourceVersionPendingAt", "_key"], name=other)
    else:
        await graph.client.execute_query(f"CREATE INDEX {other} FOR (n:Record) ON (n.connectorId, n.sourceVersionPendingAt, n.id)")
        await graph.client.execute_query("CALL db.awaitIndexes(120)")
    try:
        assert await graph.count_version_time_pending(world.connector_id) == 1
        assert [r["_key"] for r in await graph.get_version_time_pending_page(world.connector_id, 10)] == [record.id]
    finally:
        if arango:
            for index in await graph.http_client.get_indexes("records"):
                if index.get("name") == other:
                    await graph.http_client.drop_index(index["id"])
            graph._index_names.clear()
            await graph.http_client.ensure_persistent_index(
                "records", ["connectorId", "sourceVersionPendingAt", "_key"], name=PENDING_INDEX_NAME, in_background=True,
            )
        else:
            await graph.client.execute_query(f"DROP INDEX {other} IF EXISTS")
            await graph.client.execute_query(
                f"CREATE INDEX {NEO4J_PENDING_INDEX_NAME} IF NOT EXISTS FOR (n:Record) ON (n.connectorId, n.sourceVersionPendingAt, n.id)",
            )
            await graph.client.execute_query("CALL db.awaitIndexes(120)")
            graph._index_online.discard(NEO4J_PENDING_INDEX_NAME)
