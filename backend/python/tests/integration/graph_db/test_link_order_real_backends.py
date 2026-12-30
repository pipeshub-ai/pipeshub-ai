"""Order-independent links on Neo4j and ArangoDB: the cases of ``link_order_support`` on each store."""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.arango import connector_delete as arango_steps
from app.services.graph_db.neo4j import connector_delete as neo4j_steps
from tests.integration.graph_db import link_order_support as cases

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

log = logging.getLogger("link-order-it")


def _neo4j_hooks(graph: object) -> tuple:
    async def edges(org_id: str, ids: list[str]) -> list[tuple[str, str]]:
        rows = await graph.client.execute_query(
            "MATCH (f:Record)-[e:RECORD_LINK]->(t:Record) WHERE f.id IN $ids AND f.orgId = $org "
            "AND e.matchedBy IN ['url', 'key'] AND e.relationshipType = $rel RETURN f.id AS f, t.id AS t",
            parameters={"ids": ids, "org": org_id, "rel": cases.LINKED_TO},
        )
        return [(r["f"], r["t"]) for r in rows]

    async def purge(org_id: str, ids: list[str]) -> None:
        await graph.client.execute_query(
            "MATCH (n) WHERE (n:Record OR n:File OR n:LinkState) AND n.id IN $ids DETACH DELETE n",
            parameters={"ids": ids},
        )
        await graph.client.execute_query(
            "MATCH (k:LinkKey) WHERE k.orgId = $org DETACH DELETE k", parameters={"org": org_id},
        )

    async def key_edges(_org_id: str, rid: str) -> list:
        # A relationship deleted and created again gets a new element id; one only matched again keeps its own.
        rows = await graph.client.execute_query(
            "MATCH (:Record {id: $id})-[e:LIVES_AT|LIVED_AT|REFERS_TO]->(k:LinkKey) "
            "RETURN [type(e), k.id, elementId(e)] AS edge ORDER BY type(e), k.id",
            parameters={"id": rid},
        )
        return [tuple(r["edge"]) for r in rows]

    return edges, purge, key_edges


def _arango_hooks(graph: object) -> tuple:
    async def edges(org_id: str, ids: list[str]) -> list[tuple[str, str]]:
        rows = await graph.http_client.execute_aql(
            "FOR e IN recordLinks FILTER e.matchedBy IN ['url', 'key'] AND e.relationshipType == @rel "
            "LET f = PARSE_IDENTIFIER(e._from).key FILTER f IN @ids "
            "RETURN [f, PARSE_IDENTIFIER(e._to).key]",
            {"ids": ids, "rel": cases.LINKED_TO},
        )
        return [tuple(r) for r in rows]

    async def purge(org_id: str, ids: list[str]) -> None:
        for coll in ("records", "files", "links", "linkStates"):
            await graph.http_client.execute_aql(f"FOR d IN {coll} FILTER d._key IN @ids REMOVE d IN {coll}",
                                                {"ids": ids})
        await graph.http_client.execute_aql("FOR d IN linkKeys FILTER d.orgId == @org REMOVE d IN linkKeys",
                                            {"org": org_id})
        for coll in ("linkRefs", "recordLinks", "isOfType", "nodeRelations"):
            await graph.http_client.execute_aql(
                f"FOR e IN {coll} FILTER PARSE_IDENTIFIER(e._from).key IN @ids REMOVE e IN {coll}", {"ids": ids})

    async def key_edges(_org_id: str, rid: str) -> list:
        rows = await graph.http_client.execute_aql(
            "FOR e IN linkRefs FILTER e._from == CONCAT('records/', @id) SORT e._key RETURN [e._key, e._rev]",
            {"id": rid},
        )
        return [tuple(r) for r in rows]

    return edges, purge, key_edges


@pytest.fixture(params=["neo4j", "arango"])
async def make_store(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Callable[[], Awaitable[cases.LinkStore]]]:
    from tests.integration.real_graph import (
        backend_unavailable,
        connect_arango,
        connect_neo4j,
    )

    try:
        graph = await (connect_neo4j(log, monkeypatch) if request.param == "neo4j"
                       else connect_arango(log, "link_order_qa"))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    edges, purge, key_edges = (_neo4j_hooks if request.param == "neo4j" else _arango_hooks)(graph)
    made: list[cases.LinkStore] = []

    async def make() -> cases.LinkStore:
        store = cases.LinkStore(graph, f"org-lo-{uuid.uuid4().hex[:10]}", edges, purge, key_edges)
        made.append(store)
        return store

    try:
        yield make
    finally:
        for store in made:
            await store.remove()
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            with contextlib.suppress(Exception):
                await disconnect()


async def test_an_issue_and_the_page_it_pastes_join_in_either_order(make_store) -> None:
    await cases.case_both_orders_join(await make_store())


@pytest.mark.neo4j_only
async def test_saves_that_auto_commit_each_statement_join_too(make_store) -> None:
    await cases.case_both_orders_join(await make_store(), explicit=False)


async def test_each_phase_two_reading_before_the_other_save_commits_still_joins(make_store) -> None:
    await cases.case_forced_worst_case(await make_store())


async def test_a_trashed_target_hands_over_to_the_next_and_a_restore_takes_it_back(make_store) -> None:
    await cases.case_soft_delete_hands_over_and_restore_rejoins(await make_store())


@pytest.mark.parametrize("links", [None, 2], ids=["whole", "links-in-slices"])
async def test_a_deleted_connectors_target_hands_over_to_the_next(make_store, monkeypatch, links) -> None:
    if links:      # a record with more links than one transaction takes loses them first, but not the ones to its keys
        monkeypatch.setattr(neo4j_steps, "LINKS_PER_DELETE", links)
        monkeypatch.setattr(arango_steps, "EDGES_PER_DELETE", links)
    await cases.case_a_connector_delete_hands_over_to_the_next_target(await make_store())


async def test_saves_whose_phase_two_never_ran_are_repaired_by_the_lanes(make_store) -> None:
    await cases.case_crash_is_repaired_by_the_lanes(await make_store())


async def test_a_save_waiting_on_a_materialise_that_removes_the_state_keeps_its_reference(make_store) -> None:
    await cases.case_state_removal_races_a_save_that_recreates_it(await make_store())


async def test_a_probe_finishing_while_a_soft_delete_holds_its_key_keeps_the_new_token(make_store) -> None:
    await cases.case_probe_finish_keeps_a_token_set_while_it_waited(await make_store())


async def test_a_target_joining_a_holder_writes_no_field_of_the_holder(make_store) -> None:
    await cases.case_probe_materialise_writes_no_record_field(await make_store())


async def test_every_form_of_a_page_address_joins_the_page(make_store) -> None:
    await cases.case_every_form_of_a_page_address_joins(await make_store())


async def test_a_short_link_of_a_root_or_custom_context_site_joins_the_page(make_store) -> None:
    await cases.case_short_links_of_a_root_or_custom_context_join(await make_store())


async def test_a_stale_copy_upserted_after_a_newer_save_keeps_its_link_digest(make_store) -> None:
    await cases.case_a_stale_copy_keeps_the_newer_link_digest(await make_store())


async def test_a_save_from_a_stale_copy_keeps_the_address_it_wrote(make_store) -> None:
    await cases.case_a_save_from_a_stale_copy_keeps_its_own_address(await make_store())


async def test_a_save_from_a_stale_copy_keeps_the_references_it_wrote(make_store) -> None:
    await cases.case_a_save_from_a_stale_copy_keeps_its_own_references(await make_store())


async def test_an_unchanged_save_owes_no_work_and_rewrites_no_link_edge(make_store) -> None:
    await cases.case_an_unchanged_save_owes_and_rewrites_nothing(await make_store())


async def test_a_bare_key_one_site_holds_twice_joins_that_sites_first_copy(make_store) -> None:
    await cases.case_a_bare_key_one_site_holds_twice_joins_its_first_copy(await make_store())


async def test_the_backfill_takes_no_reference_from_a_link_child_trashed_on_its_own(make_store) -> None:
    await cases.case_the_backfill_skips_a_link_child_trashed_on_its_own(await make_store())


async def test_a_holder_trashed_with_its_link_children_keeps_both_links_after_restore(make_store) -> None:
    await cases.case_a_holder_trashed_with_its_children_keeps_both_links_after_restore(await make_store())


async def test_a_trashed_holder_gets_no_reference_from_a_child_trashed_in_another_batch(make_store) -> None:
    await cases.case_a_trashed_holder_gets_no_reference_from_a_child_trashed_in_another_batch(await make_store())


async def test_a_record_an_older_build_moved_is_keyed_at_its_new_address(make_store) -> None:
    await cases.case_a_record_an_older_build_moved_is_keyed_at_its_new_address(await make_store())


async def test_a_run_start_after_an_older_builds_run_walks_from_the_last_stamped_start(make_store) -> None:
    await cases.case_a_run_start_after_an_older_builds_run_walks_from_the_last_stamped_start(await make_store())


def _operators(plan: dict) -> list[tuple[str, str]]:
    return [(str(plan["operatorType"]).split("@")[0], str(plan.get("args", {}).get("Details", ""))),
            *[o for child in plan.get("children", []) for o in _operators(child)]]


@pytest.mark.neo4j_only
async def test_the_catch_up_page_seeks_the_record_change_index(make_store) -> None:
    """The catch-up page names no index hint, so the planner picks: it must seek the range index on
    ``(connectorId, updatedAtTimestamp)``, never scan the label or seek the org, whose records span every connector."""
    store = await make_store()
    graph, connector = store.graph, store.connector_id
    prefix = f"lcp-{store.run}-"
    await graph.client.execute_query(
        "UNWIND range(1, $n) AS i CALL (i) { CREATE (:Record {id: $prefix + toString(i), orgId: $org, recordType: 'TICKET', "
        "connectorId: CASE WHEN i % 8 = 0 THEN $connector ELSE $connector + '-' + toString(i % 8) END, "
        "updatedAtTimestamp: i, webUrl: 'https://example.com/' + toString(i)}) } IN TRANSACTIONS OF 2000 ROWS",
        parameters={"n": 16_000, "prefix": prefix, "org": store.org_id, "connector": connector}, plain=True,
    )
    try:
        await graph.ensure_record_change_index()
        await graph.client.execute_query("CALL db.awaitIndexes(600)", parameters={}, plain=True)
        assert await graph.record_change_index_online()
        # The planner weighs the indexes by their sampled statistics, which can still be those of a smaller graph.
        await graph.client.execute_query("CALL db.prepareForReplanning(600)", parameters={}, plain=True)

        sent: list[tuple[str, dict]] = []
        real = graph.client.execute_query

        async def spy(query: str, parameters: dict | None = None, *a: object, **kw: object) -> object:
            sent.append((query, dict(parameters or {})))
            return await real(query, parameters, *a, **kw)

        graph.client.execute_query = spy
        try:
            rows = await graph.link_catchup_page(store.org_id, connector, 12_000, "", 500)
        finally:
            graph.client.execute_query = real
        assert rows and all(r["updatedAtTimestamp"] >= 12_000 for r in rows)

        query, params = sent[-1]
        async with graph.client.driver.session(database=graph.client.database) as session:
            result = await session.run("PROFILE " + query, params)
            [r async for r in result]
            plan = (await result.consume()).profile
        operators = _operators(plan)
        assert not {"NodeByLabelScan", "AllNodesScan"} & {o for o, _ in operators}, operators
        assert any(o.startswith("NodeIndexSeek") and ":Record(connectorId, updatedAtTimestamp)" in d
                   for o, d in operators), operators
    finally:
        await graph.client.execute_query(
            "MATCH (r:Record) WHERE r.id STARTS WITH $prefix CALL (r) { DETACH DELETE r } IN TRANSACTIONS OF 2000 ROWS",
            parameters={"prefix": prefix}, plain=True,
        )


async def test_a_holder_an_older_build_resaved_owes_its_connector_a_full_sync(make_store) -> None:
    await cases.case_a_holder_an_older_build_resaved_owes_its_connector_a_full_sync(await make_store())


async def test_two_hundred_overlapping_worlds_all_join(make_store) -> None:
    await cases.case_concurrent_worlds(make_store)
