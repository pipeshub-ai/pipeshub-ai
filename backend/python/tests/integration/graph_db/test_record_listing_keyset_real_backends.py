"""A connector's record listing (``get_records_by_status``) on a real Neo4j and ArangoDB: keyset pages whose cost does not grow with the connector.

The listing used to read the type of every remaining record of the connector, collect it and sort the lot before it applied the
limit: at 300k records one page cost 3.8M db hits however deep it was, and an ``after_key`` page 1.5M. These tests gate the
statement the provider sends: Neo4j by the db hits of its PROFILE (a page of the same size in a connector 4 times larger reads the
same), ArangoDB by its plan (the limit comes before the read of the edges). Both walk the connector by ``after_key``. The
PostgreSQL provider runs the same scenarios in ``postgres/test_record_listing_keyset.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

ARANGO_DB = "record_listing_keyset_it"
PAGE = 50
SMALL, LARGE = 400, 1600
logger = logging.getLogger("record-listing-keyset-it")


def _status(i: int) -> str:
    return "COMPLETED" if i % 3 == 0 else "QUEUED"


async def _seed(graph: IGraphDBProvider, org: str, connector: str, n: int) -> list[str]:
    keys = [f"{connector}-{i:05d}" for i in range(n)]
    records = [
        {"_key": k, "orgId": org, "recordName": k, "externalRecordId": f"x-{k}", "connectorId": connector, "recordType": "FILE",
         "version": 1, "origin": "CONNECTOR", "connectorName": "GITHUB", "mimeType": "text/plain", "createdAtTimestamp": 1,
         "updatedAtTimestamp": 1, "indexingStatus": _status(i)}
        for i, k in enumerate(keys)
    ]
    files = [{"_key": k, "isFile": True, "extension": "txt", "mimeType": "text/plain", "orgId": org, "name": k} for k in keys]
    edges = [{"from_id": k, "from_collection": "records", "to_id": k, "to_collection": "files"} for k in keys]
    for start in range(0, n, 500):
        assert await graph.batch_upsert_nodes(records[start:start + 500], "records")
        assert await graph.batch_upsert_nodes(files[start:start + 500], "files")
        assert await graph.batch_create_edges(edges[start:start + 500], "isOfType")
    return keys


class World:
    def __init__(self, backend: str, graph: IGraphDBProvider, org: str, small: str, large: str, keys: dict[str, list[str]]) -> None:
        self.backend, self.graph, self.org, self.small, self.large, self.keys = backend, graph, org, small, large, keys


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        if request.param == "neo4j":
            for statement in graph._generate_performance_indexes():
                await graph.client.execute_query(statement)
            await graph.client.execute_query("CALL db.awaitIndexes(300)")
        run = uuid.uuid4().hex[:10]
        org, small, large = f"org-{run}", f"small-{run}", f"large-{run}"
        keys = {small: await _seed(graph, org, small, SMALL), large: await _seed(graph, org, large, LARGE)}

        async def remove() -> None:
            for coll, ks in (("records", keys[small] + keys[large]), ("files", keys[small] + keys[large])):
                with contextlib.suppress(Exception):
                    await graph.delete_nodes_and_edges(ks, coll)
        cleanup.push_async_callback(remove)
        yield World(request.param, graph, org, small, large, keys)


async def _walk(w: World, connector: str, statuses: list[str] | None, **kw: Any) -> list[str]:  # noqa: ANN401
    seen, after = [], None
    while page := await w.graph.get_records_by_status(w.org, connector, statuses, limit=PAGE, after_key=after, **kw):
        seen += [r.id for r in page]
        after = page[-1].id
    return seen


async def test_the_walk_returns_each_record_of_the_connector_once_in_id_order(world: World) -> None:
    assert await _walk(world, world.small, None) == sorted(world.keys[world.small])


async def test_a_status_filter_walk_returns_exactly_that_status(world: World) -> None:
    keys = world.keys[world.small]
    done = sorted(k for i, k in enumerate(keys) if _status(i) == "COMPLETED")
    assert await _walk(world, world.small, ["COMPLETED"]) == done
    assert await _walk(world, world.small, ["COMPLETED", "QUEUED"]) == sorted(keys)
    assert await _walk(world, world.small, ["NOT_STARTED"]) == []


async def test_a_record_that_leaves_the_filter_during_the_walk_does_not_make_it_skip_a_neighbour(world: World) -> None:
    seen, after, moved = [], None, False
    while page := await world.graph.get_records_by_status(world.org, world.small, ["QUEUED"], limit=PAGE, after_key=after):
        seen += [r.id for r in page]
        after = page[-1].id
        if not moved:   # the first page's records finish indexing while the walk is in progress
            moved = True
            for key in seen:
                assert await world.graph.update_node(key, "records", {"indexingStatus": "COMPLETED"})
    assert seen == sorted(k for i, k in enumerate(world.keys[world.small]) if _status(i) == "QUEUED")


async def test_a_run_of_records_with_no_type_is_skipped_without_ending_the_walk_or_short_changing_a_page(world: World) -> None:
    """More untyped records in a row than a page holds: the listing leaves them out and still fills every page."""
    untyped = [f"{world.small}-00100x{j:03d}" for j in range(3 * PAGE)]
    assert await world.graph.batch_upsert_nodes([
        {"_key": k, "orgId": world.org, "recordName": k, "externalRecordId": f"x-{k}", "connectorId": world.small, "recordType": "FILE",
         "version": 1, "origin": "CONNECTOR", "connectorName": "GITHUB", "mimeType": "text/plain", "createdAtTimestamp": 1,
         "updatedAtTimestamp": 1, "indexingStatus": "QUEUED"} for k in untyped], "records")
    try:
        first = await world.graph.get_records_by_status(world.org, world.small, None, limit=PAGE, after_key=world.keys[world.small][99])
        assert [r.id for r in first] == world.keys[world.small][100:100 + PAGE]
        assert await _walk(world, world.small, None) == sorted(world.keys[world.small])
    finally:
        await world.graph.delete_nodes_and_edges(untyped, "records")


async def test_an_offset_is_refused(world: World) -> None:
    with pytest.raises(ValueError, match="after_key"):
        await world.graph.get_records_by_status(world.org, world.small, None, limit=PAGE, offset=PAGE)


async def _capture_all(w: World, connector: str, statuses: list[str] | None, after_key: str) -> list[tuple[str, dict]]:
    """The statements and bindings the provider sends for one page (ArangoDB: one per status)."""
    client = w.graph.client if w.backend == "neo4j" else w.graph.http_client
    method = "execute_query" if w.backend == "neo4j" else "execute_aql"
    sent: list[tuple[str, dict]] = []
    original = getattr(client, method)

    async def spy(query: str, parameters: dict | None = None, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        sent.append((query, dict(parameters or {})))
        return await original(query, parameters, *a, **k)
    setattr(client, method, spy)
    try:
        page = await w.graph.get_records_by_status(w.org, connector, statuses, limit=PAGE, after_key=after_key)
    finally:
        setattr(client, method, original)
    assert len(page) == PAGE
    return sent


async def _capture(w: World, connector: str, statuses: list[str] | None, after_key: str) -> tuple[str, dict]:
    (query, params), = await _capture_all(w, connector, statuses, after_key)
    return query, params


def _operators(plan: dict) -> list[dict]:
    return [plan, *(op for child in plan.get("children", []) for op in _operators(child))]


async def _neo4j_hits(graph: Any, query: str, params: dict) -> tuple[int, list[str]]:  # noqa: ANN401
    async with graph.client.driver.session(database=graph.client.database) as session:
        summary = await (await session.run(f"PROFILE {query}", params)).consume()
    ops = _operators(summary.profile)
    return sum(op.get("dbHits", 0) for op in ops), [op["operatorType"].split("@")[0] for op in ops]


STATUS_SETS = [None, ["QUEUED"], ["COMPLETED", "QUEUED"]]


@pytest.mark.parametrize("statuses", STATUS_SETS, ids=["no-filter", "one-status", "two-statuses"])
async def test_neo4j_a_page_costs_the_same_in_a_connector_four_times_larger(world: World, statuses: list[str] | None) -> None:
    if world.backend != "neo4j":
        pytest.skip("not applicable on arango: the db hits gate reads a Neo4j PROFILE")
    small_key, large_key = world.keys[world.small][SMALL // 2], world.keys[world.large][SMALL // 2]
    small = await _neo4j_hits(world.graph, *await _capture(world, world.small, statuses, small_key))
    large = await _neo4j_hits(world.graph, *await _capture(world, world.large, statuses, large_key))
    assert large[0] <= small[0] * 1.15, (small, large)
    # the type is read for the page, after the limit: no Expand of IS_OF_TYPE under a sort of the whole connector
    assert not {"Union", "Distinct"} & set(large[1]), large[1]   # an OR in the visibility test splits the seek and sorts the connector


async def test_neo4j_a_deep_page_costs_what_the_first_page_costs(world: World) -> None:
    if world.backend != "neo4j":
        pytest.skip("not applicable on arango: the db hits gate reads a Neo4j PROFILE")
    first = await _neo4j_hits(world.graph, *await _capture(world, world.large, None, ""))
    deep = await _neo4j_hits(world.graph, *await _capture(world, world.large, None, world.keys[world.large][LARGE - 2 * PAGE - 1]))
    assert deep[0] <= first[0] * 1.15, (first[0], deep[0])


async def _arango_reads(world: World, query: str, binds: dict) -> tuple[int, int]:
    """(rows read from the isOfType edge collection, from records) while the statement runs, from its profile."""
    client = world.graph.http_client
    session = await client._get_session()
    async with session.post(
        f"{client.base_url}/_db/{client.database}/_api/cursor",
        json={"query": query, "bindVars": binds, "options": {"profile": 2}, "batchSize": 1000},
    ) as resp:
        body = await resp.json()
    plan = {n["id"]: n for n in body["extra"]["plan"]["nodes"]}
    items = {n["id"]: n.get("items", 0) for n in body["extra"]["stats"]["nodes"]}
    def read(collection: str) -> int:
        return sum(items.get(i, 0) for i, n in plan.items() if n.get("collection") == collection and n["type"] in ("IndexNode", "EnumerateCollectionNode"))
    return read("isOfType"), read("records")


@pytest.mark.parametrize("statuses", STATUS_SETS, ids=["no-filter", "one-status", "two-statuses"])
async def test_arango_a_page_reads_the_edges_of_its_own_records_in_a_connector_four_times_larger(world: World, statuses: list[str] | None) -> None:
    if world.backend != "arango":
        pytest.skip("not applicable on neo4j: the gate reads an ArangoDB profile")
    async def reads(connector: str) -> tuple[int, int]:
        sent = await _capture_all(world, connector, statuses, world.keys[connector][SMALL // 2])
        per_statement = [await _arango_reads(world, query, params) for query, params in sent]
        return sum(r[0] for r in per_statement), sum(r[1] for r in per_statement)
    small, large = await reads(world.small), await reads(world.large)
    # the edges and the records read for a page do not grow with the connector (the records of one status are fewer than its
    # connector's, so the connector's size is the only thing that differs between the two runs)
    assert large[0] <= small[0] * 1.15 + PAGE, (small, large)
    assert large[1] <= small[1] * 1.15 + PAGE, (small, large)


async def test_neo4j_the_statement_uses_no_deprecated_form_and_a_status_filter_seeks_the_status_index(world: World) -> None:
    if world.backend != "neo4j":
        pytest.skip("not applicable on arango: the gate reads a Neo4j result summary")
    for statuses, index_property in ((None, None), (["QUEUED"], "indexingStatus"), (["QUEUED", "COMPLETED"], "indexingStatus")):
        query, params = await _capture(world, world.large, statuses, world.keys[world.large][SMALL // 2])
        async with world.graph.client.driver.session(database=world.graph.client.database) as session:
            summary = await (await session.run(f"PROFILE {query}", params)).consume()
        notes = " ".join(str(n) for n in [*(summary.notifications or []), *(getattr(summary, "gql_status_objects", None) or [])])
        assert "DEPRECAT" not in notes.upper(), notes
        assert not [op for op in _operators(summary.profile) if "IndexScan" in op["operatorType"]], "a scan of the whole index"
        seeks = [op for op in _operators(summary.profile) if "IndexSeek" in op["operatorType"]]
        assert seeks, (statuses, " ".join(op["operatorType"] for op in _operators(summary.profile)))
        if index_property:   # one seek per status of (connectorId, indexingStatus, id), not the connector index plus a filter
            assert all(index_property in op["args"].get("Details", "") for op in seeks), [op["args"] for op in seeks]
        else:
            assert all("indexingStatus" not in op["args"].get("Details", "") for op in seeks), [op["args"] for op in seeks]


async def test_arango_the_scan_uses_the_named_index_and_no_sort_whatever_the_statistics(world: World) -> None:
    """The planner chose [orgId, connectorId, indexingStatus, _key] for a no-filter page once the statistics aged (a fresh store did not)."""
    if world.backend != "arango":
        pytest.skip("not applicable on neo4j: the plan gate reads an ArangoDB explain")
    client = world.graph.http_client
    session = await client._get_session()
    for statuses, fields in ((None, ["connectorId", "_key"]), (["QUEUED"], ["orgId", "connectorId", "indexingStatus", "_key"])):
        for query, binds in await _capture_all(world, world.large, statuses, world.keys[world.large][SMALL // 2]):
            async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain", json={"query": query, "bindVars": binds}) as resp:
                nodes = (await resp.json())["plan"]["nodes"]
            scans = [n for n in nodes if n["type"] == "IndexNode" and n.get("collection") == "records"]
            assert scans and all(n["indexes"][0]["fields"] == fields for n in scans), [(n["type"], n.get("indexes")) for n in scans]
            scan_ids = {n["id"] for n in scans}
            sorts_under_scan = [n for n in nodes if n["type"] == "SortNode" and set(n.get("dependencies", [])) & scan_ids]
            assert not sorts_under_scan, nodes


async def _seed_mixed_case(w: World) -> tuple[str, list[str]]:
    connector = f"mixed-{uuid.uuid4().hex[:8]}"
    keys = ["A1", "a2", "B3", "b4", "C5", "c6", "D7", "d8"]
    records = [{"_key": k, "orgId": w.org, "recordName": k, "externalRecordId": f"x-{connector}-{k}", "connectorId": connector,
                "recordType": "FILE", "version": 1, "origin": "CONNECTOR", "connectorName": "GITHUB", "mimeType": "text/plain",
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "indexingStatus": "QUEUED" if i % 2 else "FAILED"}
               for i, k in enumerate(keys)]
    # keys are only unique per run: prefix keeps the case pattern and the order of the prefix
    keys = [f"{connector}-{k}" for k in keys]
    for record, key in zip(records, keys):
        record["_key"] = key
    assert await w.graph.batch_upsert_nodes(records, "records")
    assert await w.graph.batch_upsert_nodes([{"_key": k, "isFile": True, "extension": "txt", "mimeType": "text/plain", "orgId": w.org, "name": k} for k in keys], "files")
    assert await w.graph.batch_create_edges([{"from_id": k, "from_collection": "records", "to_id": k, "to_collection": "files"} for k in keys], "isOfType")
    return connector, keys


async def test_a_multi_status_walk_over_keys_of_mixed_case_lists_each_record_once(world: World) -> None:
    connector, keys = await _seed_mixed_case(world)
    try:
        for page in (1, 2, 3, 5):
            seen, after = [], None
            while rows := await world.graph.get_records_by_status(world.org, connector, ["QUEUED", "FAILED"], limit=page, after_key=after):
                seen += [r.id for r in rows]
                after = rows[-1].id
            assert sorted(seen) == sorted(keys) and len(seen) == len(set(seen)), (page, seen)
    finally:
        await world.graph.delete_nodes_and_edges(keys, "records")
        await world.graph.delete_nodes_and_edges(keys, "files")


async def test_a_repeated_status_is_one_status_and_a_none_is_refused(world: World) -> None:
    once = await _walk(world, world.small, ["QUEUED"])
    assert await _walk(world, world.small, ["QUEUED", "QUEUED"]) == once and len(once) == len(set(once))
    with pytest.raises(ValueError, match="None"):
        await world.graph.get_records_by_status(world.org, world.small, [None], limit=PAGE)
