"""One person node per Atlassian Cloud account, on Neo4j 5.26 and ArangoDB 3.12: the people merge job and its provider
methods against real servers. The cases are in ``people_merge_support``; PostgreSQL runs them in
``postgres/test_merge_people.py``.

  cd backend/python && NEO4J_IT_URI=... NEO4J_IT_PASSWORD=... ARANGO_IT_URL=... ARANGO_IT_PASSWORD=... \\
    pytest tests/integration/graph_db/test_merge_people_real_backends.py -m integration
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest
from neo4j import AsyncGraphDatabase

from app.config.constants.arangodb import CollectionNames as C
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
    from collections.abc import AsyncIterator, Callable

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


async def _named(graph: Any, org: str) -> cases.Named:  # noqa: ANN401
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
    out: cases.Named = {}
    for row in rows or []:
        out.setdefault(str(row["r"]), set()).add((str(row["t"]), str(row["p"])))
    return out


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
        yield cases.Store(graph, org, _named, _persons, _dangling, _self_loops)


@pytest.fixture
async def arango(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[cases.Store]:
    async with contextlib.AsyncExitStack() as stack:
        graph = await _connect("arango", monkeypatch, stack)
        org = f"org-pm-{uuid.uuid4().hex[:10]}"
        stack.push_async_callback(_cleanup, graph, org)
        yield cases.Store(graph, org, _named, _persons, _dangling, _self_loops)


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
    await cases.check_null_edge_type(store, monkeypatch)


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


async def test_an_upsert_of_the_key_racing_a_rekey_leaves_one_holder(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    writer = "mark_people_merged" if hasattr(store.graph, "mark_people_merged") else "merge_people"
    await cases.check_upsert_races_a_rekey(store, monkeypatch, writer)


async def test_a_group_that_cannot_fold_is_not_rewritten(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_a_blocked_group_is_not_rewritten(store, monkeypatch)


async def test_the_merge_methods_fold_only_people_of_the_org_that_hold_no_access(store: cases.Store) -> None:
    await cases.check_provider_contract(store)
