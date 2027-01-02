"""A code path is looked up within its connector and repo on the real graph stores: the neighbour tool answers exactly as the org-wide lookup did,
under every way a repo is named and with none (the ambiguity report), and reads the same few documents whether 10 or 200 repos hold the path.
Rows written before the scope existed are filled by the start-up backfill, which a crash leaves unmarked and a second run finishes.

The same checks as tests/integration/graph_db/postgres/test_code_path_scope.py. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD.
"""
from __future__ import annotations

import contextlib
import logging
import os
import uuid
from typing import TYPE_CHECKING

import pytest

from app.agents.actions.code_graph import ops
from app.config.constants.arangodb import Connectors
from app.core.org_context import for_org
from app.migrations import code_path_scope_migration as migration
from app.models.entities import RecordGroup, RecordGroupType
from tests.integration.graph_db import code_path_scope_support as world_of
from tests.integration.real_graph import backend_unavailable, connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]
LOG = logging.getLogger("code-path-scope-real-backends")


@pytest.fixture(autouse=True)
def _enforce_org_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """The product's default mode: the backfill calls the store with no org under a system context, which only an org_optional method allows."""
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")


async def _neo4j_strip_scope(g: IGraphDBProvider, org: str) -> None:
    await g.client.execute_query("MATCH (c:Codefiles) WHERE c.orgId = $org REMOVE c.connectorId, c.recordGroupId", {"org": org})
    await g.client.execute_query("MATCH (g:RecordGroup) WHERE g.orgId = $org REMOVE g.repoKey", {"org": org})


# Per store: how to connect, and how to strip the scope fields as rows written before them lack them.
STORES = {
    "neo4j": (connect_neo4j, _neo4j_strip_scope),
}


@pytest.fixture(params=list(STORES))
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, object]]:
    if os.environ.get("PYTEST_XDIST_WORKER"):
        pytest.skip("the backfill reads and marks every org of the shared store: run without pytest-xdist (CI runs these files serially)")
    connect, strip = STORES[request.param]
    try:
        g = await connect(LOG, monkeypatch)
    except Exception as exc:
        backend_unavailable(request.param, exc)
    try:
        yield g, strip
    finally:
        with contextlib.suppress(Exception):
            await g.disconnect()


def _org() -> str:
    return f"org-cps-{uuid.uuid4().hex[:10]}"


def ctx(org: str) -> contextlib.AbstractContextManager:
    return for_org(org, job="code-path-scope-test")


async def _one_call(g: IGraphDBProvider, org: str, connector: str, world: dict, counter: world_of.RowCounter) -> int:
    before = counter.rows
    with ctx(org):
        await world_of.get_neighbour_impl(graph_provider=g, connector_id=connector, org_id=org, user_id=world["user_id"], repo="acme/repo3",
                                          file_path=world_of.PATH, qualified_name="function:main", direction="any", depth=1)
    return counter.rows - before


async def test_the_scoped_lookup_answers_as_the_org_wide_one_and_reads_the_same_rows_at_10_and_200_repos(store, monkeypatch) -> None:
    g, _ = store
    counter = world_of.RowCounter(g)
    counter.install(monkeypatch)
    reads: dict[str, dict[int, int]] = {"org-wide": {}, "scoped": {}}
    for repos in (10, 200):
        org, connector = _org(), f"conn-cps-{uuid.uuid4().hex[:8]}"
        with ctx(org):
            world = await world_of.write_world(g, org, connector, repos)
        ops._SCOPED_ORGS.clear()
        with ctx(org):
            assert not await migration.scope_ready(g, org)
            before = await world_of.answers(g, org, connector, world)
        reads["org-wide"][repos] = await _one_call(g, org, connector, world, counter)
        await world_of.backfill(g, LOG)
        with ctx(org):
            assert await migration.scope_ready(g, org)
            after = await world_of.answers(g, org, connector, world)
        reads["scoped"][repos] = await _one_call(g, org, connector, world, counter)
        assert after == before
        assert before["acme/repo3"].get("neighbors") is not None and "error" not in before["acme/repo3"], before["acme/repo3"]
        assert before["None"].get("raised") == "AmbiguousRepoError", before["None"]       # 10 or 200 repos hold the path: the ambiguity is reported
    assert reads["scoped"][200] == reads["scoped"][10], reads
    assert reads["org-wide"][200] > reads["org-wide"][10], reads              # the old lookup read every repo's file at the path


async def test_rows_written_before_the_scope_are_filled_and_a_backfill_cut_short_leaves_no_marker(store, monkeypatch) -> None:
    g, strip = store
    org, connector = _org(), f"conn-cps-{uuid.uuid4().hex[:8]}"
    with ctx(org):
        world = await world_of.write_world(g, org, connector, 5)
    await strip(g, org)
    ops._SCOPED_ORGS.clear()
    with ctx(org):
        before = await world_of.answers(g, org, connector, world)

    real = g.backfill_code_path_scope
    calls = {"n": 0}

    async def cut_short(limit: int = 5000, *, org_id: str | None = None, cursor: object = None) -> int:
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("stopped mid-backfill")
        return await real(limit=3, org_id=org_id, cursor=cursor)
    monkeypatch.setattr(g, "backfill_code_path_scope", cut_short)
    await world_of.backfill(g, LOG)      # the org's failure is logged; it stays unmarked
    with ctx(org):
        assert not await migration.scope_ready(g, org)
        assert await world_of.answers(g, org, connector, world) == before      # half-filled rows: still the org-wide lookup
    monkeypatch.setattr(g, "backfill_code_path_scope", real)

    assert await world_of.backfill(g, LOG) > 0
    with ctx(org):
        assert await migration.scope_ready(g, org)
        files = {d["_key"]: d for d in await g.get_nodes_by_field_in("codeFiles", "_key", world["records"], raise_on_error=True)}
        groups = {d["_key"]: d for d in await g.get_nodes_by_field_in("recordGroups", "_key", [x for pair in world["groups"] for x in pair],
                                                                        raise_on_error=True)}
        assert {(d["connectorId"], d["recordGroupId"]) for d in files.values()} == {(connector, code) for _, code in world["groups"]}
        assert {groups[top]["repoKey"] for top, _ in world["groups"]} == {f"repo{i}" for i in range(5)}
        assert {groups[code]["repoKey"] for _, code in world["groups"]} == {"code repository"}
        assert await world_of.answers(g, org, connector, world) == before
    await g.backfill_code_path_scope()      # again: a filled row is not touched
    with ctx(org):
        again = {d["_key"]: d for d in await g.get_nodes_by_field_in("codeFiles", "_key", world["records"], raise_on_error=True)}
    assert {k: (d["connectorId"], d["recordGroupId"]) for k, d in again.items()} == {k: (d["connectorId"], d["recordGroupId"]) for k, d in files.items()}


async def test_a_repo_key_is_casefolded_in_python_not_by_the_store(store) -> None:
    """Cypher's toLower is not casefold: "Straße" must key as "strasse", as the tool computes it."""
    g, strip = store
    org = _org()
    with ctx(org):
        # The backfill walks the store's orgs, so the group's org exists, as it does for every group a connector writes.
        await g.batch_upsert_nodes([{"_key": org, "accountType": "enterprise", "isActive": True, "name": "path-scope"}], "organizations")
        group = RecordGroup(org_id=org, name="acme/Straße", external_group_id=f"ext-{org}", group_type=RecordGroupType.REPOSITORY,
                            connector_name=Connectors.GITHUB, connector_id="conn-cps")
        await g.batch_upsert_record_groups([group])
    await strip(g, org)
    await world_of.backfill(g, LOG)
    with ctx(org):
        rows = await g.get_nodes_by_filters("recordGroups", {"orgId": org, "repoKey": "strasse"}, return_fields=["_key"], raise_on_error=True)
    assert [r["_key"] for r in rows] == [group.id]


@pytest.mark.parametrize("how", ["batch_update_nodes", "update_node", "batch_upsert_nodes", "batch_upsert_records"])
async def test_a_code_record_moved_to_another_repo_is_found_in_the_new_repo_only(store, how) -> None:
    """The scoped lookup reads the code file's copy of its record's group: every write that moves the record moves the copy with it."""
    g, _ = store
    org, connector = _org(), f"conn-cps-{uuid.uuid4().hex[:8]}"
    with ctx(org):
        world = await world_of.write_world(g, org, connector, 5)
    await world_of.backfill(g, LOG)
    moved, new_group = world["records"][3], world["groups"][4][1]
    with ctx(org):
        if how == "batch_update_nodes":
            await g.batch_update_nodes([{"id": moved, "recordGroupId": new_group}], "records")
        elif how == "update_node":
            await g.update_node(moved, "records", {"recordGroupId": new_group})
        elif how == "batch_upsert_records":
            await g.batch_upsert_records([world["record_objects"][3].model_copy(update={"record_group_id": new_group})])
        else:
            doc = await g.get_document(moved, "records")
            await g.batch_upsert_nodes([{**doc, "recordGroupId": new_group}], "records")
        scoped = {repo: await world_of.records_at(g, org, connector, world, repo) for repo in ("acme/repo3", "acme/repo4")}
    assert scoped == {"acme/repo3": [], "acme/repo4": sorted([moved, world["records"][4]])}, scoped
    ops._SCOPED_ORGS.clear()
    with ctx(org):
        await g.remove_sync_point(migration.marker_key(org), "syncPoints")         # the org-wide lookup, as the oracle
        assert not await migration.scope_ready(g, org)
        assert {repo: await world_of.records_at(g, org, connector, world, repo) for repo in ("acme/repo3", "acme/repo4")} == scoped


async def test_a_batch_that_updates_nothing_while_rows_remain_does_not_end_the_backfill(store, monkeypatch) -> None:
    g, strip = store
    await world_of.early_zero_backfill(g, LOG, monkeypatch, lambda org: strip(g, org))


async def test_an_external_org_is_not_walked(store) -> None:
    g, strip = store
    await world_of.external_org_is_not_walked(g, LOG, lambda org: strip(g, org))


async def test_many_orgs_with_nothing_pending_cost_one_pass(store, monkeypatch) -> None:
    g, _ = store
    await world_of.many_orgs_with_nothing_pending_cost_one_pass(g, LOG, monkeypatch)


async def test_several_orgs_are_filled_and_a_second_start_does_nothing(store, monkeypatch) -> None:
    g, strip = store
    await world_of.several_orgs_are_filled_and_a_second_start_does_nothing(g, LOG, monkeypatch, lambda org: strip(g, org))


async def test_an_org_with_leftovers_does_not_keep_another_org_unmarked(store, monkeypatch) -> None:
    g, strip = store
    await world_of.org_with_leftovers_does_not_block_another(g, LOG, monkeypatch, lambda org: strip(g, org))


async def test_the_walk_resumes_after_the_last_key(store, monkeypatch) -> None:
    g, strip = store
    await world_of.keyed_walk_reads_each_code_file_once(g, LOG, monkeypatch, lambda org: strip(g, org))


async def test_unscoped_rows_written_after_the_settle_are_still_found(store) -> None:
    g, strip = store
    await world_of.unscoped_rows_after_the_settle_are_still_found(g, LOG, lambda org: strip(g, org))



def _operators(plan: dict) -> list[str]:
    return [plan["operatorType"], *[o for child in plan.get("children", []) for o in _operators(child)]]


async def test_both_scoped_lookups_seek_an_index_on_the_path(store) -> None:
    """The scoped lookup (org, path, connector) and the one for rows without the scope (org, path, no connector) both start from an index seek."""
    from neo4j import AsyncGraphDatabase

    from tests.integration.real_graph import NEO4J_PASSWORD
    from tests.support import it_backends
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    try:
        for where in ("n.connectorId = 'c'", "n.connectorId IS NULL"):
            async with driver.session() as session:
                result = await session.run(f"EXPLAIN MATCH (n:Codefiles) WHERE n.orgId = 'o' AND n.filePath = 'p' AND {where} RETURN n.id")
                plan = (await result.consume()).plan
            operators = _operators(plan)
            assert any("IndexSeek" in o for o in operators) and not any("NodeByLabelScan" in o for o in operators), (where, operators)
    finally:
        await driver.close()


@pytest.mark.parametrize("state", ["unkeyed", "keyed_child", "stale_key"])
@pytest.mark.parametrize("how", world_of.RECORD_WRITE_PATHS)
async def test_a_code_record_write_stamps_the_repo_key_of_an_old_build_group(store, how, state) -> None:
    g, strip = store
    await world_of.new_build_write_stamps_the_repo_key_of_an_old_build_group(g, LOG, lambda org: strip(g, org), how, state)

async def test_a_marked_org_is_skipped_and_an_unmarked_one_is_filled(store, monkeypatch) -> None:
    g, strip = store
    await world_of.marked_org_is_skipped(g, LOG, monkeypatch, lambda org: strip(g, org))


async def test_the_stamp_leaves_another_orgs_group_alone(store) -> None:
    g, strip = store
    await world_of.stamp_leaves_another_orgs_group_alone(g, LOG, lambda org: strip(g, org))


async def test_a_new_orgs_fill_beside_a_skipped_org_resumes_by_key(store, monkeypatch) -> None:
    g, strip = store
    await world_of.per_org_fill_resumes_by_key(g, LOG, monkeypatch, lambda org: strip(g, org))


@pytest.mark.parametrize("how", world_of.GENERIC_RECORD_WRITERS)
async def test_a_generic_write_that_sets_a_records_group_stamps_its_repo_key(store, how) -> None:
    g, strip = store
    await world_of.new_build_write_stamps_the_repo_key_of_an_old_build_group(g, LOG, lambda org: strip(g, org), how)



def _operators_with_details(plan: dict) -> list[tuple[str, str]]:
    return [(plan["operatorType"], plan.get("args", {}).get("Details", "")), *[o for child in plan.get("children", []) for o in _operators_with_details(child)]]


def _db_hits(plan: dict) -> int:
    return int(plan.get("args", {}).get("DbHits", 0)) + sum(_db_hits(child) for child in plan.get("children", []))


async def test_one_orgs_key_page_does_not_read_the_other_orgs(store) -> None:
    """With 20,000 code files in another org, a page of one org's unscoped code files costs the org's own rows (it read every id in front of it)."""
    import uuid as _uuid

    from neo4j import AsyncGraphDatabase

    from app.services.graph_db.neo4j.neo4j_provider import cypher_scope_page
    from tests.integration.real_graph import NEO4J_PASSWORD
    from tests.support import it_backends
    g, _ = store
    big, small = _uuid.uuid4().hex[:24], _uuid.uuid4().hex[:24]
    await g.client.execute_query("UNWIND range(1, 20000) AS i CREATE (:Codefiles {id: $big + '-' + toString(i), orgId: $big, connectorId: 'c'})", {"big": big})
    await g.client.execute_query("UNWIND range(1, 30) AS i CREATE (:Codefiles {id: $small + '-' + toString(i), orgId: $small})", {"small": small})
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    try:
        async with driver.session() as session:
            result = await session.run("PROFILE " + cypher_scope_page("Codefiles", by_org=True), {"org": small, "after": "", "limit": 10})
            rows = [r async for r in result]
            plan = (await result.consume()).profile
    finally:
        await driver.close()
        await g.client.execute_query("MATCH (c:Codefiles) WHERE c.orgId IN [$a, $b] CALL (c) { DELETE c } IN TRANSACTIONS OF 5000 ROWS", {"a": big, "b": small})
    assert len(rows) == 10
    hits = _db_hits(plan)
    assert hits < 500, (hits, plan)


async def test_a_stamp_in_a_skipped_org_clears_its_wait(store) -> None:
    g, strip = store
    await world_of.stamp_clears_the_skipped_record(g, LOG, lambda org: strip(g, org))


async def test_one_orgs_pending_check_does_not_read_the_other_orgs(store) -> None:
    """With 100,000 code files in another org, the pending check of one org costs that org's rows (a ``$org IS NULL OR`` disjunction read every code file)."""
    import uuid as _uuid

    from neo4j import AsyncGraphDatabase

    from app.services.graph_db.neo4j.neo4j_provider import cypher_scope_pending
    from tests.integration.real_graph import NEO4J_PASSWORD
    from tests.support import it_backends
    g, _ = store
    big, small = _uuid.uuid4().hex[:24], _uuid.uuid4().hex[:24]
    await g.client.execute_query("UNWIND range(1, 100000) AS i CALL (i) { CREATE (:Codefiles {id: $big + '-' + toString(i), orgId: $big, connectorId: 'c'}) } IN TRANSACTIONS OF 5000 ROWS", {"big": big})
    await g.client.execute_query("UNWIND range(1, 20) AS i CREATE (:Codefiles {id: $small + '-' + toString(i), orgId: $small, connectorId: 'c'})", {"small": small})
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    try:
        async with driver.session() as session:
            result = await session.run("PROFILE " + cypher_scope_pending("Codefiles", "Record", "RecordGroup", by_org=True), {"org": small})
            rows = [r async for r in result]
            plan = (await result.consume()).profile
    finally:
        await driver.close()
        await g.client.execute_query("MATCH (c:Codefiles) WHERE c.orgId IN [$a, $b] CALL (c) { DELETE c } IN TRANSACTIONS OF 5000 ROWS", {"a": big, "b": small})
    assert rows
    hits = _db_hits(plan)
    assert hits < 500, (hits, plan)



async def test_the_per_org_pending_check_starts_from_the_code_file_index_on_fresh_bulk_data(store) -> None:
    """Right after a bulk write the statistics are stale: the plan must still start from the code files of the org (an index seek on (orgId, id)), never from
    every record (that plan read the org's code files once per record and did not finish). Several shapes of data, each explained before anything analyses it. Smoke test that the head seeks, not a guard of the hints: at these sizes every variant of the statement plans the same; the hint guard is ``TestTheFourScopeHintsReachTheServer`` (tests/unit/services/graph_db/test_neo4j_hinted_queries.py)."""
    import uuid as _uuid

    from neo4j import AsyncGraphDatabase

    from app.services.graph_db.neo4j.neo4j_provider import cypher_scope_pending
    from tests.integration.real_graph import NEO4J_PASSWORD
    from tests.support import it_backends
    g, _ = store
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    orgs: list[str] = []
    try:
        for seed, (orgs_n, per_org) in enumerate(((3, 8000), (5, 3000), (2, 12000), (7, 1000), (4, 5000), (6, 2000))):
            ids = [_uuid.uuid4().hex[:24] for _ in range(orgs_n)]
            orgs += ids
            await g.client.execute_query(
                "UNWIND $orgs AS o UNWIND range(1, $n) AS i CALL (o, i) { CREATE (:Record {id: o + '-' + toString(i), orgId: o, connectorId: 'c', recordType: 'CODE_FILE'}) "
                "CREATE (:Codefiles {id: o + '-' + toString(i), orgId: o, connectorId: 'c'}) } IN TRANSACTIONS OF 2500 ROWS", {"orgs": ids, "n": per_org})
            async with driver.session() as session:
                result = await session.run("PROFILE " + cypher_scope_pending("Codefiles", "Record", "RecordGroup", by_org=True), {"org": ids[0]})
                [r async for r in result]
                plan = (await result.consume()).profile
            operators = _operators_with_details(plan)
            assert not any(":Record(" in d and "NodeIndexScan" in o for o, d in operators), (seed, operators)          # ``:Record(`` exactly: RecordGroup is another label
            assert any("NodeIndexSeek" in o and "Codefiles" in d and "orgId" in d for o, d in operators), (seed, operators)
            assert not any(o.startswith("NodeIndexScan") and "Codefiles" in d for o, d in operators), (seed, operators)          # a seek, never a scan of the whole index
            assert _db_hits(plan) < 3 * per_org, (seed, _db_hits(plan))          # the org's own code files, once or twice: never records times files
    finally:
        await driver.close()
        for label in ("Record", "Codefiles"):
            await g.client.execute_query(f"MATCH (c:{label}) WHERE c.orgId IN $orgs CALL (c) {{ DETACH DELETE c }} IN TRANSACTIONS OF 2500 ROWS", {"orgs": orgs})


async def test_many_orgs_beside_a_skipped_org_cost_no_store_wide_read(store, monkeypatch) -> None:
    g, strip = store
    await world_of.many_orgs_beside_a_skipped_org_cost_no_store_wide_read(g, LOG, monkeypatch, lambda org: strip(g, org))


async def test_the_page_fill_starts_from_the_pages_ids_on_fresh_bulk_data(store) -> None:
    """Right after bulk writes the fill of one page (20 unscoped code files of a new org) must seek its ids on the code files' id index and its records by id: it
    started from every record with a connector (300,000 db hits for 20 rows). Several shapes of data, each profiled before anything analyses it. Smoke test that the head seeks, not a guard of the hints: at these sizes every variant of the statement plans the same; the hint guard is ``TestTheFourScopeHintsReachTheServer`` (tests/unit/services/graph_db/test_neo4j_hinted_queries.py)."""
    import uuid as _uuid

    from neo4j import AsyncGraphDatabase

    from app.services.graph_db.neo4j.neo4j_provider import cypher_scope_fill
    from tests.integration.real_graph import NEO4J_PASSWORD
    from tests.support import it_backends
    g, _ = store
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    orgs: list[str] = []
    try:
        for seed, (orgs_n, per_org) in enumerate(((3, 8000), (4, 4000), (2, 12000), (6, 2000))):
            ids = [_uuid.uuid4().hex[:24] for _ in range(orgs_n)]
            fresh = _uuid.uuid4().hex[:24]
            orgs += [*ids, fresh]
            await g.client.execute_query(
                "UNWIND $orgs AS o UNWIND range(1, $n) AS i CALL (o, i) { CREATE (:Record {id: o + '-' + toString(i), orgId: o, connectorId: 'c', recordGroupId: 'g'}) "
                "CREATE (:Codefiles {id: o + '-' + toString(i), orgId: o, connectorId: 'c'}) } IN TRANSACTIONS OF 2500 ROWS", {"orgs": ids, "n": per_org})
            page = [f"{fresh}-{i}" for i in range(20)]
            await g.client.execute_query(
                "UNWIND $page AS id CREATE (:Record {id: id, orgId: $o, connectorId: 'c', recordGroupId: 'g'}) CREATE (:Codefiles {id: id, orgId: $o})", {"page": page, "o": fresh})
            async with driver.session() as session:
                result = await session.run("PROFILE " + cypher_scope_fill("Codefiles", "Record"), {"ids": page})
                rows = [r async for r in result]
                plan = (await result.consume()).profile
            operators = _operators_with_details(plan)
            assert rows and rows[0]["updated"] == 20, (seed, rows)
            assert not any(o.startswith("NodeIndexScan") for o, _ in operators), (seed, operators)
            assert _db_hits(plan) < 1000, (seed, _db_hits(plan))
    finally:
        await driver.close()
        for label in ("Record", "Codefiles"):
            await g.client.execute_query(f"MATCH (c:{label}) WHERE c.orgId IN $orgs CALL (c) {{ DETACH DELETE c }} IN TRANSACTIONS OF 2500 ROWS", {"orgs": orgs})



async def test_one_big_world_keeps_both_statements_on_their_seeks(store) -> None:
    """The size QA saw the planner start from the records at (3 orgs x 100,000 code files and records, written in bulk and not analysed): both statements still
    seek, the pending check on the org's code files and the page fill on its 20 ids. One world, built in batches and removed with batched plain DELETEs. Smoke test that the head seeks, not a guard of the hints: at these sizes every variant of the statement plans the same; the hint guard is ``TestTheFourScopeHintsReachTheServer`` (tests/unit/services/graph_db/test_neo4j_hinted_queries.py)."""
    import uuid as _uuid

    from neo4j import AsyncGraphDatabase

    from app.services.graph_db.neo4j.neo4j_provider import (
        cypher_scope_fill,
        cypher_scope_pending,
    )
    from tests.integration.real_graph import NEO4J_PASSWORD
    from tests.support import it_backends
    g, _ = store
    orgs, fresh = [_uuid.uuid4().hex[:24] for _ in range(3)], _uuid.uuid4().hex[:24]
    page = [f"{fresh}-{i}" for i in range(20)]
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    try:
        for org in orgs:
            await g.client.execute_query(
                "UNWIND range(1, 100000) AS i CALL (i) { CREATE (:Record {id: $o + '-' + toString(i), orgId: $o, connectorId: 'c', recordType: 'CODE_FILE'}) "
                "CREATE (:Codefiles {id: $o + '-' + toString(i), orgId: $o, connectorId: 'c'}) } IN TRANSACTIONS OF 2500 ROWS", {"o": org})
        await g.client.execute_query(
            "UNWIND $page AS id CREATE (:Record {id: id, orgId: $o, connectorId: 'c'}) CREATE (:Codefiles {id: id, orgId: $o})", {"page": page, "o": fresh})
        async with driver.session() as session:
            pending = await session.run("PROFILE " + cypher_scope_pending("Codefiles", "Record", "RecordGroup", by_org=True), {"org": orgs[0]})
            [r async for r in pending]
            pending_plan = (await pending.consume()).profile
            fill = await session.run("PROFILE " + cypher_scope_fill("Codefiles", "Record"), {"ids": page})
            fill_rows = [r async for r in fill]
            fill_plan = (await fill.consume()).profile
    finally:
        await driver.close()
        for label in ("Record", "Codefiles"):
            await g.client.execute_query(f"MATCH (c:{label}) WHERE c.orgId IN $orgs CALL (c) {{ DELETE c }} IN TRANSACTIONS OF 2500 ROWS", {"orgs": [*orgs, fresh]})
    pending_ops, fill_ops = _operators_with_details(pending_plan), _operators_with_details(fill_plan)
    assert any("NodeIndexSeek" in o and "Codefiles(orgId, id)" in d for o, d in pending_ops), pending_ops
    assert not any(o.startswith(("NodeIndexScan", "NodeByLabelScan")) for o, _ in pending_ops), pending_ops
    assert fill_rows[0]["updated"] == 20
    assert any("UniqueIndexSeek" in o and "Codefiles(id)" in d for o, d in fill_ops), fill_ops
    assert not any(o.startswith(("NodeIndexScan", "NodeByLabelScan")) for o, _ in fill_ops), fill_ops
    assert _db_hits(fill_plan) < 1000, _db_hits(fill_plan)
    assert _db_hits(pending_plan) < 3 * 100000 + 2000, _db_hits(pending_plan)          # the org's own 100,000 files once, never records times files


async def test_the_backfill_bumps_the_record_of_each_code_file_it_fills(store, monkeypatch) -> None:
    # the code file is the record's type row: its write bumps the record, as every type-row write does
    from app.services.graph_db import attr_rev

    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    g, strip = store
    org, connector = _org(), f"conn-cps-{uuid.uuid4().hex[:8]}"
    with ctx(org):
        world = await world_of.write_world(g, org, connector, 2)
    await strip(g, org)
    with ctx(org):
        revs = {d["_key"]: d.get("attrRev") for d in await g.get_nodes_by_field_in("records", "_key", world["records"], raise_on_error=True)}
    with ctx(org):
        assert await g.backfill_code_path_scope(org_id=org, cursor=None) > 0
    with ctx(org):
        after = {d["_key"]: d.get("attrRev") for d in await g.get_nodes_by_field_in("records", "_key", world["records"], raise_on_error=True)}
    assert {k: after[k] - revs[k] for k in revs} == dict.fromkeys(revs, 1)


async def test_a_listing_pinned_to_one_repo_names_nothing_of_another(store) -> None:
    g, _strip = store
    await world_of.a_pinned_listing_keeps_to_its_repo(g, LOG, ctx)
