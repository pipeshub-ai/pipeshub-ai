"""One person node per Atlassian Cloud account on PostgreSQL: the cases of ``people_merge_support``, as Neo4j and
ArangoDB run them in ``test_merge_people_real_backends.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.core.db import uow
from tests.integration.graph_db import people_merge_support as cases

from .pg_support import OrgBound, StandInProvider, new_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = pytest.mark.integration


@pytest.fixture
async def store(pg_db) -> AsyncIterator[cases.Store]:
    org = new_org()
    graph = OrgBound(StandInProvider(logging.getLogger("pm"), pg_db), org)
    try:
        yield cases.Store(graph, org, _edges, _persons, _dangling, _self_loops)
    finally:
        from app.core.org_context import OrgContext, bind

        with bind(OrgContext(org, None, "job", "job:test", "t")):
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def _edges(graph: Any, org: str) -> list[tuple[str, str, str]]:  # noqa: ANN401
    rows = await graph._q(lambda tx: tx.fetch(
        "SELECT CASE WHEN e.to_coll = 'person' THEN e.from_id ELSE e.to_id END AS r, e.doc->>'edgeType' AS t, "
        "CASE WHEN e.to_coll = 'person' THEN e.to_id ELSE e.from_id END AS p FROM graph.edges e WHERE e.org_id = $1 "
        "AND e.coll = 'entityRelations' AND (e.to_coll = 'person' OR e.from_coll = 'person') "
        "AND NOT (e.to_coll = 'person' AND e.from_coll = 'person')", org), None)
    return [(str(row["r"]), str(row["t"]), str(row["p"])) for row in rows]


async def _persons(graph: Any, org: str) -> dict[str, dict[str, Any]]:  # noqa: ANN401
    rows = await graph._q(lambda tx: tx.fetch(
        "SELECT id, doc->>'sourceKey' AS sk, doc->>'email' AS email, doc->'updatedAtTimestamp' AS ts FROM graph.nodes "
        "WHERE org_id = $1 AND coll = 'person'", org), None)
    return {str(r["id"]): {"sourceKey": r["sk"], "email": r["email"], "updatedAtTimestamp": r["ts"]} for r in rows}


async def _dangling(graph: Any, org: str) -> int:  # noqa: ANN401
    return int(await graph._q(lambda tx: tx.fetchval(
        "SELECT count(*) FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND ("
        "NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = e.org_id AND n.coll = e.from_coll AND n.id = e.from_id) OR "
        "NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = e.org_id AND n.coll = e.to_coll AND n.id = e.to_id))", org), None))


async def _self_loops(graph: Any, org: str) -> int:  # noqa: ANN401
    return int(await graph._q(lambda tx: tx.fetchval(
        "SELECT count(*) FROM graph.edges WHERE org_id = $1 AND coll = 'entityRelations' AND from_coll = to_coll AND from_id = to_id",
        org), None))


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


async def test_an_edge_without_an_edge_type_is_not_stored(store: cases.Store) -> None:
    """So there is never one to move here."""
    k = await cases.seed_apps(store.graph, store.org)
    await cases.add_people(store.graph, k, {"pC": (f"{k['conf']}:acc-4", 5, None)}, store.org)
    edge = {"_from": f"{C.RECORDS.value}/{k['r1']}", "_to": f"{C.PEOPLE.value}/{k['pC']}", "createdAtTimestamp": 1,
            "updatedAtTimestamp": 1}
    await store.graph.batch_create_entity_relations([edge, {**edge, "edgeType": "ASSIGNED_TO"}])
    assert await store.edges(store.graph, store.org) == [(k["r1"], "ASSIGNED_TO", k["pC"])]


async def test_an_edge_between_the_two_nodes_is_dropped_not_looped(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_no_self_loop(store, monkeypatch)


async def test_a_run_stopped_between_any_two_steps_leaves_each_account_once(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_crash_between_batches(store, monkeypatch)


_MERGE_STATEMENTS = ("pipeshub:graph.mark_people_merged", "pipeshub:graph.move_merged_person_relations",
                     "pipeshub:graph.delete_merged_person", "pipeshub:graph.merge_people")


async def test_a_failure_inside_any_transaction_leaves_each_account_once(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_at(n: int) -> Callable[[], None]:
        seen = {"writes": 0}
        originals = {name: getattr(uow.Tx, name) for name in ("execute", "fetch", "fetchval")}

        def wrap(name: str) -> Any:  # noqa: ANN401
            real = originals[name]

            async def failing(self: Any, sql: str, *args: Any) -> Any:  # noqa: ANN401
                if any(s in sql for s in _MERGE_STATEMENTS):
                    seen["writes"] += 1
                    if seen["writes"] == n:
                        raise RuntimeError("injected")
                return await real(self, sql, *args)
            return failing
        for name in originals:
            setattr(uow.Tx, name, wrap(name))
        return lambda: [setattr(uow.Tx, name, fn) for name, fn in originals.items()] and None
    await cases.check_crash_inside_a_transaction(store, monkeypatch, fail_at)


@contextlib.asynccontextmanager
async def _hold(graph: Any, org: str, folded: str) -> AsyncIterator[None]:  # noqa: ANN401
    """The row locks of every entity relation of ``folded``, held by an open transaction."""
    held, release = asyncio.Event(), asyncio.Event()

    async def go(tx: Any) -> None:  # noqa: ANN401
        rows = await tx.fetch("SELECT 1 FROM graph.edges WHERE org_id = $1 AND coll = 'entityRelations' AND to_coll = 'person' "
                              "AND to_id = $2 FOR UPDATE", org, folded)
        assert len(rows) == 3
        held.set()
        await release.wait()
    task = asyncio.create_task(graph._q(go, None, write=True))
    waiting = asyncio.create_task(held.wait())
    try:
        await asyncio.wait({task, waiting}, return_when=asyncio.FIRST_COMPLETED, timeout=20)
        assert held.is_set(), task
        yield
    finally:
        waiting.cancel()
        release.set()
        await task


async def _blocked(graph: Any) -> int:  # noqa: ANN401
    return int(await graph._q(lambda tx: tx.fetchval(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0"), None))


async def _together(graph: Any, org: str, folded: str, actors: list[Any]) -> list[Any]:  # noqa: ANN401
    return await cases.held_together(_hold(graph, org, folded), lambda: _blocked(graph), actors)


@pytest.mark.parametrize(("first", "second"), cases.CONCURRENT)
async def test_two_writers_on_a_folded_node_leave_one_edge_per_record(
    store: cases.Store, monkeypatch: pytest.MonkeyPatch, first: str, second: str,
) -> None:
    await cases.check_concurrent_writers(store, monkeypatch, _together, first, second)


async def test_a_sync_and_a_drain_on_the_same_records_lose_nobody(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """The drain never waits for a record while it holds one, so neither side is ended here."""
    runs, moved = await cases.check_a_sync_and_a_drain_on_the_same_records(store, monkeypatch, lambda: _blocked(store.graph))
    assert runs == 1
    assert isinstance(moved, int), repr(moved)


async def test_a_save_that_names_a_folded_person_is_moved_later(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_a_save_that_names_a_folded_person_is_moved_later(store, monkeypatch, lambda: _blocked(store.graph))


async def test_a_run_passes_over_records_a_writer_holds(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every record of one folded person is held, more than a batch: the run ends, does the next person, and counts the one it
    left. The run after it finishes that one."""
    cases.no_grace(monkeypatch)
    monkeypatch.setattr(cases.job, "MOVE_BATCH", 2)
    g, org = store.graph, store.org
    k = await cases.seed_apps(g, org)
    await cases.add_people(g, k, {
        "pJ": (f"{k['jira']}:acc-17", 1, None), "pC": (f"{k['conf']}:acc-17", 5, None),
        "pH": (f"{k['jira']}:acc-18", 1, None), "pL": (f"{k['conf']}:acc-18", 5, None)}, org)
    await cases.name(g, [(f"r{i}", "pC", "ASSIGNED_TO") for i in range(1, 6)] + [("r6", "pL", "ASSIGNED_TO")], k)
    held, release = asyncio.Event(), asyncio.Event()

    async def writer(tx: Any) -> None:  # noqa: ANN401
        await tx.fetch("SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[]) FOR NO KEY UPDATE",
                       org, [k[f"r{i}"] for i in range(1, 6)])
        held.set()
        await release.wait()
    task = asyncio.create_task(g._q(writer, None, write=True))
    try:
        async with asyncio.timeout(20):
            await held.wait()
            run = await cases.merge(store)
    finally:
        release.set()
        await task
    assert (run.folded, run.moved, run.deleted, run.waiting, run.failed) == (2, 1, 1, 1, 0)
    assert set(await store.persons(g, org)) == {k["pJ"], k["pC"], k["pH"]}
    run = await cases.merge(store)
    assert (run.moved, run.deleted, run.waiting) == (5, 1, 0)
    assert sorted(await store.edges(g, org)) == [*((k[f"r{i}"], "ASSIGNED_TO", k["pJ"]) for i in range(1, 6)), (k["r6"], "ASSIGNED_TO", k["pH"])]


async def test_a_survivor_folded_later_takes_every_person_folded_into_it(store: cases.Store) -> None:
    await cases.check_repoint_is_paged(store)


async def test_a_settled_namespace_costs_a_few_range_reads(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_a_settled_namespace_is_cheap(store, monkeypatch)


async def test_an_upsert_of_the_key_racing_a_rekey_leaves_one_holder(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    writer = "mark_people_merged" if hasattr(store.graph, "mark_people_merged") else "merge_people"
    await cases.check_upsert_races_a_rekey(store, monkeypatch, writer)


async def test_a_group_that_cannot_fold_is_not_rewritten(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_a_blocked_group_is_not_rewritten(store, monkeypatch)


async def test_two_holders_of_one_key_are_never_folded_wrongly(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing but the upsert's lock keeps a key to one person here, and a lookup by key answers its lowest id. Two written
    past the upsert under the namespace key: the merge reads both under the lock and leaves the group alone, one attempt a
    run. Two under one legacy key: the run meets each of them, and both end as the one person."""
    cases.no_grace(monkeypatch)
    g, org = store.graph, store.org
    k = await cases.seed_apps(g, org)
    await cases.add_people(g, k, {
        "pJ": (f"{cases.NS}:acc-20", 1, None), "pN": (f"{cases.NS}:acc-20", 2, None), "pC": (f"{k['conf']}:acc-20", 3, None),
        "pH": (f"{k['conf']}:acc-21", 1, None), "pL": (f"{k['conf']}:acc-21", 2, None)}, org)
    await cases.name(g, [("r1", "pJ", "ASSIGNED_TO"), ("r2", "pN", "ASSIGNED_TO"), ("r3", "pC", "ASSIGNED_TO"),
                         ("r4", "pH", "ASSIGNED_TO"), ("r5", "pL", "ASSIGNED_TO")], k)
    alone = {p: (await store.persons(g, org))[k[p]] for p in ("pJ", "pN", "pC")}
    for _ in range(2):
        counting = cases.Counting(g)
        run = await cases.merge_namespace_people(counting, org, cases.NS)
        assert (run.complete, run.failed, run.blocked) == (True, 0, 1)
        persons = await store.persons(g, org)
        assert {p: persons[k[p]] for p in alone} == alone
        (one,) = set(persons) - {k[p] for p in alone}
        assert one in (k["pH"], k["pL"]) and persons[one]["sourceKey"] == f"{cases.NS}:acc-21"
        assert sorted(await store.edges(g, org)) == sorted(
            (k[r], "ASSIGNED_TO", p) for r, p in (("r1", k["pJ"]), ("r2", k["pN"]), ("r3", k["pC"]), ("r4", one), ("r5", one)))
    # Settled: the second run asked for the blocked group alone, once.
    assert counting.calls.count("mark_people_merged") == 1


async def test_the_second_holder_of_a_legacy_key_folds_when_the_first_is_kept(store: cases.Store, monkeypatch: pytest.MonkeyPatch) -> None:
    await cases.check_second_holders_of_a_legacy_key_fold(store, monkeypatch)


async def test_the_merge_methods_fold_only_people_of_the_org_that_hold_no_access(store: cases.Store) -> None:
    await cases.check_provider_contract(store)
