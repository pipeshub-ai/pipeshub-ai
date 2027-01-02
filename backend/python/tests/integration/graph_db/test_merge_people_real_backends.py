"""One person node per Atlassian Cloud account, on Neo4j 5.26 and ArangoDB 3.12: the people merge job and its provider
methods against real servers. The cases are in ``people_merge_support``; PostgreSQL runs them in
``postgres/test_merge_people.py``.

  cd backend/python && NEO4J_IT_URI=... NEO4J_IT_PASSWORD=... ARANGO_IT_URL=... ARANGO_IT_PASSWORD=... \\
    pytest tests/integration/graph_db/test_merge_people_real_backends.py -m integration
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest
from neo4j import AsyncGraphDatabase

from app.config.constants.arangodb import CollectionNames as C
from app.services.graph_db.arango.arango_http_client import ArangoQueryError
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db import people_merge_support as cases
from tests.integration.real_graph import (
    NEO4J_PASSWORD,
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger(__name__)
ARANGO_DB = "merge_people_it"


async def _cleanup(graph: Any, org: str) -> None:  # noqa: ANN401
    if isinstance(graph, Neo4jProvider):
        await graph.client.execute_query(
            "MATCH (n) WHERE n.id STARTS WITH $org OR n.orgId STARTS WITH $org DETACH DELETE n", parameters={"org": org},
        )
        return
    aql = graph.http_client.execute_aql
    for edges in (C.ENTITY_RELATIONS.value, C.PERMISSION.value, C.ORG_APP_RELATION.value):
        await aql(f"FOR e IN {edges} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) REMOVE e IN {edges}",
                  {"org": org})
    for docs in (C.RECORDS.value, C.PEOPLE.value, C.APPS.value, C.ORGS.value):
        await aql(f"FOR d IN {docs} FILTER STARTS_WITH(d._key, @org) OR d.orgId == @org REMOVE d IN {docs}", {"org": org})


async def _edges(graph: Any, org: str) -> list[tuple[str, str, str]]:  # noqa: ANN401
    if isinstance(graph, Neo4jProvider):
        rows = await graph.client.execute_query(
            "MATCH (r:Record)-[e:ENTITYRELATIONS]-(p:Person) WHERE p.orgId = $org "
            "RETURN r.id AS r, e.edgeType AS t, p.id AS p", parameters={"org": org},
        )
    else:
        rows = await graph.http_client.execute_aql(
            f"FOR e IN {C.ENTITY_RELATIONS.value} FILTER STARTS_WITH(e._to, @people) OR STARTS_WITH(e._from, @people) "
            "LET out = STARTS_WITH(e._from, @people) LET p = DOCUMENT(out ? e._from : e._to) FILTER p.orgId == @org "
            "FILTER NOT STARTS_WITH(out ? e._to : e._from, @people) "
            "RETURN {r: PARSE_IDENTIFIER(out ? e._to : e._from).key, t: e.edgeType, p: p._key}",
            {"org": org, "people": f"{C.PEOPLE.value}/"},
        )
    return [(str(row["r"]), str(row["t"]), str(row["p"])) for row in rows or []]


async def _persons(graph: Any, org: str) -> dict[str, dict[str, Any]]:  # noqa: ANN401
    if isinstance(graph, Neo4jProvider):
        rows = await graph.client.execute_query(
            "MATCH (p:Person) WHERE p.orgId = $org RETURN p.id AS id, p.sourceKey AS sourceKey, p.email AS email, "
            "p.updatedAtTimestamp AS updatedAtTimestamp", parameters={"org": org},
        )
    else:
        rows = await graph.http_client.execute_aql(
            f"FOR p IN {C.PEOPLE.value} FILTER p.orgId == @org "
            "RETURN {id: p._key, sourceKey: p.sourceKey, email: p.email, updatedAtTimestamp: p.updatedAtTimestamp}",
            {"org": org},
        )
    return {str(r["id"]): {k: r[k] for k in ("sourceKey", "email", "updatedAtTimestamp")} for r in rows or []}


async def _dangling(graph: Any, org: str) -> int:  # noqa: ANN401
    if isinstance(graph, Neo4jProvider):
        return 0      # a relationship cannot outlive its node
    rows = await graph.http_client.execute_aql(
        f"FOR e IN {C.ENTITY_RELATIONS.value} FILTER CONTAINS(e._from, @org) OR CONTAINS(e._to, @org) "
        "FILTER DOCUMENT(e._from) == null OR DOCUMENT(e._to) == null COLLECT WITH COUNT INTO n RETURN n", {"org": org},
    )
    return int(rows[0]) if rows else 0


async def _self_loops(graph: Any, org: str) -> int:  # noqa: ANN401
    if isinstance(graph, Neo4jProvider):
        rows = await graph.client.execute_query(
            "MATCH (p:Person)-[e:ENTITYRELATIONS]->(p) WHERE p.orgId = $org RETURN count(e) AS n", parameters={"org": org},
        )
        return int(rows[0]["n"]) if rows else 0
    rows = await graph.http_client.execute_aql(
        f"FOR e IN {C.ENTITY_RELATIONS.value} FILTER CONTAINS(e._from, @org) AND e._from == e._to "
        "COLLECT WITH COUNT INTO n RETURN n", {"org": org},
    )
    return int(rows[0]) if rows else 0


async def _connect(kind: str, monkeypatch: pytest.MonkeyPatch, stack: contextlib.AsyncExitStack) -> Any:  # noqa: ANN401
    try:
        graph = await (connect_neo4j(logger, monkeypatch) if kind == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(kind, exc)
    disconnect = getattr(graph, "disconnect", None)
    if disconnect is not None:
        stack.push_async_callback(disconnect)
    return graph


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[cases.Store]:
    async with contextlib.AsyncExitStack() as stack:
        graph = await _connect(request.param, monkeypatch, stack)
        org = f"org-pm-{uuid.uuid4().hex[:10]}"
        stack.push_async_callback(_cleanup, graph, org)
        yield cases.Store(graph, org, _edges, _persons, _dangling, _self_loops)


@pytest.fixture
async def arango(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[cases.Store]:
    async with contextlib.AsyncExitStack() as stack:
        graph = await _connect("arango", monkeypatch, stack)
        org = f"org-pm-{uuid.uuid4().hex[:10]}"
        stack.push_async_callback(_cleanup, graph, org)
        yield cases.Store(graph, org, _edges, _persons, _dangling, _self_loops)


async def test_apps_typed_as_the_connector_factory_writes_them_are_found(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_apps_typed_as_the_factory_writes_them(store, monkeypatch)


async def test_one_account_is_one_person_and_every_record_names_the_same_accounts(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_one_node_per_account(store, monkeypatch)


async def test_a_rerun_changes_nothing_and_folds_what_an_older_pod_wrote(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_rerun_and_old_pod(store, monkeypatch)


async def test_a_folded_node_is_deleted_only_after_the_grace(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_a_folded_node_waits_for_the_grace(store, monkeypatch)


async def test_an_edge_written_to_an_id_read_before_the_merge_ends_on_the_survivor(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_read_then_link_race(store, monkeypatch)


async def test_an_emailed_person_survives_an_older_one_without_email(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_emailed_survives_older_no_email(store, monkeypatch)


async def test_an_emailed_person_takes_the_key_from_the_namespace_holder(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_emailed_takes_the_key_from_the_holder(store, monkeypatch)


async def test_two_people_with_different_emails_both_stay(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_two_emails_both_stay(store, monkeypatch)


async def test_edges_move_in_bounded_batches(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_moves_in_batches(store, monkeypatch)


async def test_an_edge_without_an_edge_type_moves(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neo4j may hold one from before the edge schema. ArangoDB's own schema refuses to store one."""
    g = store.graph
    if isinstance(g, Neo4jProvider):
        await cases.check_null_edge_type(store, monkeypatch, lambda record, person: g.client.execute_query(
            "MATCH (r:Record {id: $r}), (p:Person {id: $p}) "
            "CREATE (r)-[:ENTITYRELATIONS {createdAtTimestamp: 1, updatedAtTimestamp: 1}]->(p)",
            parameters={"r": record, "p": person}))
        return
    k = await cases.seed_apps(g, store.org)
    await cases.add_people(g, k, {"pC": (f"{k['conf']}:acc-4", 5, None)}, store.org)
    with pytest.raises(ArangoQueryError, match="entity relations schema"):
        await g.batch_create_entity_relations([
            {"_from": f"{C.RECORDS.value}/{k['r1']}", "_to": f"{C.PEOPLE.value}/{k['pC']}", "createdAtTimestamp": 1,
             "updatedAtTimestamp": 1}])
    assert await store.edges(g, store.org) == []


async def test_an_edge_between_the_two_nodes_is_dropped_not_looped(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_no_self_loop(store, monkeypatch)


async def test_a_run_stopped_between_any_two_steps_leaves_each_account_once(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_crash_between_batches(store, monkeypatch)


async def test_a_failure_inside_any_arango_transaction_leaves_each_account_once(arango: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    client = arango.graph.http_client
    real = client.execute_aql

    def fail_at(n: int) -> Callable[[], None]:
        seen = {"writes": 0}

        async def failing(query: str, *a: Any, **kw: Any) -> Any:  # noqa: ANN401
            if any(op in query for op in ("INSERT ", "REMOVE ", "UPDATE ")) and C.PEOPLE.value in query + str(kw) + str(a):
                seen["writes"] += 1
                if seen["writes"] == n:
                    raise RuntimeError("injected")
            return await real(query, *a, **kw)
        client.execute_aql = failing
        return lambda: setattr(client, "execute_aql", real)
    await cases.check_crash_inside_a_transaction(arango, monkeypatch, fail_at)


@contextlib.asynccontextmanager
async def _neo4j_hold(graph: Neo4jProvider, folded: str) -> AsyncIterator[None]:
    """The write lock of every entity relation of ``folded``, held by an open transaction."""
    txn = await graph.begin_transaction([], [C.ENTITY_RELATIONS.value], explicit=True)
    try:
        rows = await graph.client.execute_query(
            "MATCH (:Person {id: $id})-[e:ENTITYRELATIONS]-() SET e.createdAtTimestamp = e.createdAtTimestamp RETURN count(e) AS n",
            parameters={"id": folded}, txn_id=txn)
        assert rows[0]["n"] == 3
        yield
    finally:
        await graph.rollback_transaction(txn)


async def _neo4j_blocked(graph: Neo4jProvider) -> int:
    # A statement of its own may wait for a lock in its commit, which is shown as closing.
    rows = await graph.client.execute_query(
        "SHOW TRANSACTIONS YIELD status WHERE status STARTS WITH 'Blocked' OR status = 'Closing' RETURN count(*) AS n")
    return int(rows[0]["n"])


async def _neo4j_waiting(graph: Neo4jProvider) -> int:
    """Transactions inside a statement that waits for a lock. A closing one may be an earlier read on its way out, so it doesn't show a meeting."""
    rows = await graph.client.execute_query("SHOW TRANSACTIONS YIELD status WHERE status STARTS WITH 'Blocked' RETURN count(*) AS n")
    return int(rows[0]["n"])


def _blocked(graph: Any) -> Callable[[], Awaitable[int]]:  # noqa: ANN401
    async def nobody() -> int:
        return 0      # ArangoDB refuses a second writer after a short wait: its writer ends
    return (lambda: _neo4j_waiting(graph)) if isinstance(graph, Neo4jProvider) else nobody


async def _together(graph: Any, _org: str, folded: str, actors: list[Any]) -> list[Any]:  # noqa: ANN401
    """Neo4j: both wait on the folded node's edges. ArangoDB does not wait for a writer, it refuses the second: the first
    actor is held inside its transaction (a drain after it read its batch, a save after it wrote its new edges) until the
    second has ended."""
    if isinstance(graph, Neo4jProvider):
        return await cases.held_together(_neo4j_hold(graph, folded), lambda: _neo4j_blocked(graph), actors)
    client, real = graph.http_client, graph.http_client.execute_aql
    inside, go_on = asyncio.Event(), asyncio.Event()

    async def held(query: str, *a: Any, **kw: Any) -> Any:  # noqa: ANN401
        mine = asyncio.current_task() is first
        if mine and "PARSE_IDENTIFIER(e._to).collection IN @collections" in query:
            inside.set()
            await go_on.wait()
        out = await real(query, *a, **kw)
        if mine and "LIMIT @limit RETURN e" in query:
            inside.set()
            await go_on.wait()
        return out
    client.execute_aql = held
    try:
        first = asyncio.create_task(actors[0]())
        async with asyncio.timeout(20):
            await inside.wait()
        second = (await asyncio.gather(actors[1](), return_exceptions=True))[0]
        assert not first.done(), "the first writer ended before the second: the two did not interleave"
        go_on.set()
        return [(await asyncio.gather(first, return_exceptions=True))[0], second]
    finally:
        go_on.set()
        client.execute_aql = real


@pytest.mark.parametrize(("first", "second"), cases.CONCURRENT)
async def test_two_writers_on_a_folded_node_leave_one_edge_per_record(
    store: cases.Store, monkeypatch: pytest.MonkeyPatch, first: str, second: str,
) -> None:
    await cases.check_concurrent_writers(store, monkeypatch, _together, first, second)


async def test_a_survivor_folded_later_takes_every_person_folded_into_it(store: cases.Store) -> None:
    await cases.check_repoint_is_paged(store)


async def test_a_settled_namespace_costs_a_few_range_reads(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_a_settled_namespace_is_cheap(store, monkeypatch)


async def test_the_range_read_seeks_the_source_key_index(store: cases.Store) -> None:
    """The statement the job pages with starts from the (orgId, sourceKey) index, never a label or collection scan."""
    g = store.graph
    seen: list[tuple[str, dict]] = []
    if isinstance(g, Neo4jProvider):
        real = g.client.execute_query

        async def capture(query: str, parameters: dict | None = None, **kw: Any) -> Any:  # noqa: ANN401
            seen.append((query, parameters or {}))
            return await real(query, parameters=parameters, **kw)
        g.client.execute_query = capture
        try:
            await g.get_people_by_source_key_range(store.org, "conn-1:", after_key="", limit=5)
        finally:
            g.client.execute_query = real
        driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
        try:
            async with driver.session() as session:
                result = await session.run("EXPLAIN " + seen[0][0], seen[0][1])
                plan = (await result.consume()).plan
        finally:
            await driver.close()

        def ops(p: dict) -> list[str]:
            return [p["operatorType"], *[o for c in p.get("children", []) for o in ops(c)]]
        operators = ops(plan)
        assert any("IndexSeek" in o for o in operators), operators
        assert not any("LabelScan" in o or "AllNodesScan" in o for o in operators), operators
        return
    await cases.seed_settled(store)      # among a handful of people every index costs the same, and any may be taken
    client = g.http_client
    real_aql = client.execute_aql

    async def capture_aql(query: str, bind_vars: dict | None = None, **kw: Any) -> Any:  # noqa: ANN401
        seen.append((query, bind_vars or {}))
        return await real_aql(query, bind_vars, **kw)
    client.execute_aql = capture_aql
    try:
        await g.get_people_by_source_key_range(store.org, "conn-1:", after_key="", limit=5)
    finally:
        client.execute_aql = real_aql
    session = await client._get_session()
    async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain",
                            json={"query": seen[0][0], "bindVars": seen[0][1]}) as resp:
        body = await resp.json()
    nodes = body["plan"]["nodes"]
    index_nodes = [n for n in nodes if n["type"] == "IndexNode"]
    assert index_nodes and index_nodes[0]["indexes"][0]["fields"] == ["orgId", "sourceKey"], nodes
    assert not any(n["type"] == "EnumerateCollectionNode" for n in nodes), nodes
    assert not any(n["type"] == "SortNode" for n in nodes), nodes      # the index's order, so a page stops at its limit


async def _index_rows(graph: Any, query: str, params: dict[str, Any]) -> int:  # noqa: ANN401
    """The index entries the store read to answer ``query``, from its own profile."""
    if isinstance(graph, Neo4jProvider):
        driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
        try:
            async with driver.session() as session:
                result = await session.run("PROFILE " + query, params)
                profile = (await result.consume()).profile
        finally:
            await driver.close()

        def most(p: dict) -> int:
            return max([int(p.get("rows") or 0), *(most(c) for c in p.get("children", []))])
        return most(profile)
    client = graph.http_client
    session = await client._get_session()
    async with session.post(f"{client.base_url}/_db/{client.database}/_api/cursor",
                            json={"query": query, "bindVars": params, "options": {"profile": 1}, "batchSize": 1000}) as resp:
        body = await resp.json()
    stats = body["extra"]["stats"]
    return int(stats["scannedIndex"]) + int(stats["scannedFull"])


async def test_a_page_reads_no_further_than_its_limit(store: cases.Store) -> None:
    """By entries read, not by plan shape, among 10,000 settled people whose keys sort after the prefix: the first page of
    a connector with three legacy people, a page deep inside a long range, and the empty range of the folded nodes."""
    g, limit = store.graph, 100
    prefix = await cases.seed_settled(store)
    target = g.client if isinstance(g, Neo4jProvider) else g.http_client
    name = "execute_query" if isinstance(g, Neo4jProvider) else "execute_aql"
    real, seen = getattr(target, name), []

    async def capture(query: str, params: dict | None = None, *, parameters: dict | None = None,
                      bind_vars: dict | None = None, **kw: Any) -> Any:  # noqa: ANN401
        given = params or parameters or bind_vars or {}
        seen.append((query, given))
        return await real(query, given, **kw)
    setattr(target, name, capture)
    try:
        few = await g.get_people_by_source_key_range(store.org, prefix, limit=limit)
        deep = await g.get_people_by_source_key_range(store.org, f"{cases.NS}:", after_key=f"{cases.NS}:q-08999", limit=limit)
        none = await g.get_people_by_source_key_range(store.org, "~merged:", limit=limit)
    finally:
        setattr(target, name, real)
    assert [r["sourceKey"] for r in few] == [f"{prefix}l-{i}" for i in range(3)]
    assert [r["sourceKey"] for r in deep] == [f"{cases.NS}:q-{i:05d}" for i in range(9000, 9100)]
    assert none == []
    read = [await _index_rows(g, query, params) for query, params in seen]
    assert len(read) == 3 and max(read) <= limit + 10, read


@pytest.mark.neo4j_only
async def test_a_batch_of_moves_reads_no_further_than_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A person named by 3,000 records: every batch would read all that are left if it sorted them first."""
    limit = 100
    async with contextlib.AsyncExitStack() as stack:
        g = await _connect("neo4j", monkeypatch, stack)
        org = f"org-pm-{uuid.uuid4().hex[:10]}"
        stack.push_async_callback(_cleanup, g, org)
        from_id, into_id = f"{org}-from", f"{org}-into"
        await g.client.execute_query(
            "CREATE (p:Person {id: $f, orgId: $org, sourceKey: '~merged:' + $i + ':' + $f}), (:Person {id: $i, orgId: $org, sourceKey: 'ns:a'}) "
            "WITH p UNWIND range(1, 3000) AS n CREATE (:Record {id: $org + '-r' + n, orgId: $org})-[:ENTITYRELATIONS {edgeType: 'ASSIGNED_TO'}]->(p)",
            parameters={"f": from_id, "i": into_id, "org": org})
        real, seen = g.client.execute_query, []

        async def capture(query: str, parameters: dict | None = None, **kw: Any) -> Any:  # noqa: ANN401
            seen.append((query, parameters or {}))
            return await real(query, parameters=parameters, **kw)
        g.client.execute_query = capture
        assert await g.move_merged_person_relations(org, from_id, into_id, limit=limit) == limit
        g.client.execute_query = real
        [(query, params)] = seen
        assert await _index_rows(g, query, params) <= 2 * limit


async def test_a_sync_and_a_drain_on_the_same_records_lose_nobody(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_a_sync_and_a_drain_on_the_same_records(store, monkeypatch, _blocked(store.graph))


async def test_a_save_that_names_a_folded_person_is_moved_later(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_a_save_that_names_a_folded_person_is_moved_later(store, monkeypatch, _blocked(store.graph))


async def test_an_upsert_of_the_key_racing_a_rekey_leaves_one_holder(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    writer = "mark_people_merged" if hasattr(store.graph, "mark_people_merged") else "merge_people"
    await cases.check_upsert_races_a_rekey(store, monkeypatch, writer)


async def test_a_group_that_cannot_fold_is_not_rewritten(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_a_blocked_group_is_not_rewritten(store, monkeypatch)


async def test_the_merge_methods_fold_only_people_of_the_org_that_hold_no_access(store: cases.Store) -> None:
    await cases.check_provider_contract(store)
