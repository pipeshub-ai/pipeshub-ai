"""On a real Neo4j: the retirement guard, each drop's plan, and the parkedWhileOff flag.

Runs in backend-matrix on the Neo4j leg (NEO4J_IT_URI); the ArangoDB and PostgreSQL stores keep their indexes (the Block diet there waits for
the review's R-2 and R-4), and the flag is a Neo4j index key only.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.agents.actions.code_graph import ops as code_ops
from app.config.constants.arangodb import ProgressStatus
from app.config.constants.neo4j import collection_to_label
from app.core.org_context import for_org
from app.services.graph_db.neo4j.index_retirement import (
    RETIRED_INDEXES,
    SCHEMA_GENERATION,
    UnknownFleet,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.user_errors import CONNECTOR_OFF
from tests.integration.real_graph import backend_unavailable, connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]
logger = logging.getLogger("index-diet-it")
OFF = ProgressStatus.AUTO_INDEX_OFF.value
OLD = [r.name for r in RETIRED_INDEXES]
GATED = [r.name for r in RETIRED_INDEXES if not r.any_fleet]      # an older member may need these: they wait for a verdict
NEW = ["block_connector_name_folded", "record_parked_flag", "record_duplicate_reconcile_flag"]
SCANS = {"Sort", "Top", "PartialTop", "NodeByLabelScan", "AllNodesScan"}


class Fleet:
    def __init__(self, generation: int | None) -> None:
        self.generation = generation

    async def oldest_schema_generation(self) -> int | None:
        return self.generation


@pytest.fixture
async def neo(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Neo4jProvider]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await connect_neo4j(logger, monkeypatch)
        except Exception as exc:
            backend_unavailable("neo4j", exc)
        assert isinstance(provider, Neo4jProvider)
        cleanup.push_async_callback(provider.disconnect)

        async def restore() -> None:
            provider.fleet_verdict = UnknownFleet()
            await provider.ensure_schema()       # an unknown fleet keeps the indexes, and creates the old ones a retirement removed

        cleanup.push_async_callback(restore)
        yield provider


async def indexes(p: Neo4jProvider) -> dict[str, str]:
    rows = await p.client.execute_query("SHOW INDEXES YIELD name, state RETURN name, state")
    return {r["name"]: r["state"] for r in rows}


async def create_retired(p: Neo4jProvider) -> None:
    """Every retired index, as a store of an older release has them."""
    for name, props in {
        "block_org_record_qualified_name": "n.orgId, n.recordId, n.qualifiedName", "block_org_qualified_name": "n.orgId, n.qualifiedName",
        "block_org_group_name": "n.orgId, n.recordGroupId, n.name", "block_org_connector_name_folded": "n.orgId, n.connectorId, n.nameFolded",
        "record_duplicate_reconcile_pending": "n.duplicateReconcilePending, n.duplicateReconcileDueAt",
        "record_parked_while_off": "n.connectorId, n.indexingStatus, n.reason, n.id",
    }.items():
        await p.client.execute_query(f"CREATE INDEX {name} IF NOT EXISTS FOR (n:{'Block' if name.startswith('block') else 'Record'}) ON ({props})")
    await p.client.execute_query("CALL db.awaitIndexes(120)")
    have = await indexes(p)
    assert all(name in have for name in OLD), [n for n in OLD if n not in have]


async def settle(p: Neo4jProvider) -> None:
    """What a store that has been up for a while has and a bulk load has not yet: statistics for the planner. Resampling is only scheduled by
    the procedures, so the indexes the cases read are resampled by name and the call waits for the sampler before the plan caches are cleared.
    (The parked walk no longer depends on it: its statement carries a hint.)"""
    await p.client.execute_query("CALL db.awaitIndexes(120)")
    names = await p.client.execute_query("SHOW INDEXES YIELD name, labelsOrTypes WHERE any(l IN labelsOrTypes WHERE l IN ['Block', 'Record']) RETURN name")
    for row in names:
        await p.client.execute_query("CALL db.resampleIndex($name)", parameters={"name": row["name"]})
    await p.client.execute_query("CALL db.resampleOutdatedIndexes()")
    await asyncio.sleep(3)
    await p.client.execute_query("CALL db.clearQueryCaches()")


async def profile(p: Neo4jProvider, query: str, **params: Any) -> tuple[int, list[str], str]:  # noqa: ANN401
    async with p.client.driver.session(database=p.client.database) as session:
        result = await session.run("PROFILE " + query, params)
        await result.data()        # every row, as a caller reads them: the plan's counts are complete only then
        summary = await result.consume()
    ops: list[str] = []

    def walk(node: dict[str, Any]) -> int:
        ops.append(str(node["operatorType"]).split("@")[0])
        return int(node.get("dbHits") or 0) + sum(walk(c) for c in node.get("children", []))

    plan = summary.profile
    return walk(plan), ops, str(plan["args"].get("string-representation", ""))


class Captured:
    """The statements a provider call sends (what the code builds, not a string written here to look like it), for PROFILE."""

    def __init__(self, provider: Neo4jProvider) -> None:
        self.statements: list[tuple[str, dict[str, Any]]] = []
        self._provider, self._run = provider, provider.client.execute_query

    async def __aenter__(self) -> Captured:
        async def spy(query: str, parameters: dict[str, Any] | None = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            self.statements.append((query, dict(parameters or {})))
            return await self._run(query, parameters, *args, **kwargs)

        self._provider.client.execute_query = spy
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._provider.client.execute_query = self._run

    async def profile(self, match: str) -> tuple[int, list[str], str]:
        """PROFILE of the last captured statement that contains ``match``, with the parameters it was sent with."""
        query, params = [st for st in self.statements if match in st[0]][-1]
        return await profile(self._provider, query, **params)


# ---- the guard on the real store ----------------------------------------------------------------------------------------------------


async def test_an_unknown_or_older_fleet_keeps_what_it_may_need_and_a_clean_one_retires_the_rest_and_they_stay_retired(neo: Neo4jProvider) -> None:
    for verdict in (UnknownFleet(), Fleet(SCHEMA_GENERATION - 1)):
        await create_retired(neo)
        neo.fleet_verdict = verdict
        assert await neo.ensure_schema()
        await neo.client.execute_query("CALL db.awaitIndexes(60)")
        assert await neo.ensure_schema()      # the replacements are online now
        have = await indexes(neo)
        assert [n for n in OLD if n in have] == GATED
        assert all(name in have for name in NEW)

    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    assert await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    assert await neo.ensure_schema()      # the replacements are online now: a start that found them populating retires on the next
    have = await indexes(neo)
    assert [n for n in OLD if n in have] == [], "retired"
    assert all(have[n] == "ONLINE" for n in NEW)
    assert await neo.ensure_schema()
    assert [n for n in OLD if n in await indexes(neo)] == [], "a later start does not create a retired index again"


# ---- the plan of each statement that lost an index ------------------------------------------------------------------------------------


async def seed_blocks(p: Neo4jProvider, org: str, connector: str, record: str, group: str, count: int, run: str) -> None:
    await p.client.execute_query(
        "UNWIND range(0, $n - 1) AS i CREATE (:Block {id: $run + '-' + $record + '-' + toString(i), orgId: $org, connectorId: $c, recordId: $record, recordGroupId: $g, "
        "name: 'name' + toString(i), nameFolded: 'name' + toString(i), qualifiedName: 'method:Q' + toString(i), runTag: $run})",
        parameters={"n": count, "run": run, "record": record, "org": org, "c": connector, "g": group})


async def test_the_symbol_lookup_of_a_file_and_the_name_lookup_read_by_index_after_the_drops_whatever_the_label_holds(
    neo: Neo4jProvider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The symbol lookup of a file as the code sends it (`get_nodes_by_filters` with the name in the database filter): a seek of Block(recordId) that returns the one
    block, on a 12-block and on a 5,000-block file."""
    run = uuid.uuid4().hex[:8]
    org, connector, group = f"org-{run}", f"conn-{run}", f"grp-{run}"
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    await neo.ensure_schema()
    try:
        await seed_blocks(neo, org, connector, f"small-{run}", group, 12, run)
        await seed_blocks(neo, org, connector, f"big-{run}", group, 5_000, run)
        await seed_blocks(neo, org, connector, f"other-{run}", group, 20_000, run)
        await settle(neo)
        hits: dict[str, int] = {}
        for record in (f"small-{run}", f"big-{run}"):
            async def records_for_path(*_a: Any, _record: str = record, **_k: Any) -> tuple[list[str], str]:  # noqa: ANN401
                return [_record], "src/f.py"

            monkeypatch.setattr(code_ops, "_records_for_path", records_for_path)
            async with Captured(neo) as cap:
                found = await code_ops.resolve_symbol(neo, org, "src/f.py", "method:Q7", connector)      # the code's own statement, not one written here
            assert found is not None and found["qualifiedName"] == "method:Q7"
            hits[record], ops, plan = await cap.profile("MATCH (n:Block)")
            assert not (SCANS & set(ops)) and "Block(recordId)" in plan, plan
        # With 189 gone the seek reads the file's index entries and tests the name on them (about 2 hits per block); with the name picked in
        # Python every block of the file is returned with its properties (75,001 hits at 5,000 blocks).
        assert hits[f"big-{run}"] < 20_000, ("the lookup returns the file's blocks", hits)
        # The name lookup: the index without the orgId prefix is chosen, and a seek costs the rows of the name
        async with Captured(neo) as cap:
            await neo.get_documents_paginated("blocks", limit=100, filters={"orgId": org, "connectorId": connector, "nameFolded": "name3"}, sort_field="_key", raise_on_error=True)
        h6, ops6, plan6 = await cap.profile("nameFolded")
        assert not ({"NodeByLabelScan", "AllNodesScan"} & set(ops6)) and "Block(connectorId, nameFolded)" in plan6, plan6
        assert h6 < 400, h6
    finally:
        await neo.client.execute_query("MATCH (n:Block {runTag: $run}) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS", parameters={"run": run})


async def test_the_resolve_of_a_symbol_still_finds_it_by_name_inside_the_file(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector, group, record = f"org-{run}", f"conn-{run}", f"grp-{run}", f"rec-{run}"
    await seed_blocks(neo, org, connector, record, group, 12, run)
    try:
        rows = await neo.get_nodes_by_filters(collection="blocks", filters={"orgId": org, "recordId": record, "connectorId": connector}, raise_on_error=True)
        assert [r for r in rows if r.get("qualifiedName") == "method:Q7"][:1], "the symbol is among the file's blocks"
    finally:
        await neo.client.execute_query("MATCH (n:Block {runTag: $run}) DETACH DELETE n", parameters={"run": run})


async def test_the_messages_of_one_channel_are_read_by_their_index_and_not_from_the_whole_connector(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    messages = [record(f"{run}-{i}", run, run, "COMPLETED", run, recordType="MESSAGE", externalGroupId=f"ch{i % 200}", connectorName="SLACK",
                       version=0, updatedAtTimestamp=1, sourceCreatedAtTimestamp=i, sourceLastModifiedTimestamp=i) for i in range(4_000)]
    await neo.client.execute_query("UNWIND $rows AS row CREATE (n:Record) SET n = row", parameters={"rows": messages})
    try:
        await settle(neo)
        async with Captured(neo) as cap:
            found = await neo.get_slack_message_records_in_span(run, "ch7", 0, 10_000)
        assert len(found) == 20
        hits, ops, plan = await cap.profile("externalGroupId: $group_id")
        assert "Record(recordType, externalGroupId)" in plan and not ({"NodeByLabelScan", "AllNodesScan"} & set(ops)), plan
        assert hits < 1_000, ("20 messages of 4,000", hits)
    finally:
        await neo.client.execute_query("MATCH (n:Record {runTag: $run}) DETACH DELETE n", parameters={"run": run})


async def test_the_reconcile_sweep_reads_the_pending_records_alone_and_one_with_no_due_time_counts_as_due(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    await neo.ensure_schema()
    await neo.client.execute_query(
        "UNWIND range(0, 3999) AS i CREATE (n:Record {id: $run + '-' + toString(i), orgId: $run, runTag: $run}) "
        "SET n += CASE i WHEN 1 THEN {duplicateReconcilePending: true} WHEN 2 THEN {duplicateReconcilePending: true, duplicateReconcileDueAt: 50} "
        "WHEN 3 THEN {duplicateReconcilePending: true, duplicateReconcileDueAt: 500} WHEN 4 THEN {duplicateReconcilePending: false} "
        "WHEN 5 THEN {duplicateReconcilePending: true, isDeleted: true} ELSE {} END",
        parameters={"run": run})
    try:
        await settle(neo)
        async with Captured(neo) as cap:
            rows = await neo.get_records_pending_duplicate_reconcile(due_before_ms=100, limit=1_000)
        assert {r["_key"] for r in rows if r["orgId"] == run} == {f"{run}-1", f"{run}-2"}
        hits, ops, plan = await cap.profile("duplicateReconcilePending")
        assert "Record(duplicateReconcilePending)" in plan and "NodeByLabelScan" not in ops, plan
        assert hits < 500, ("4 pending records of 4,000", hits)
    finally:
        await neo.client.execute_query("MATCH (n:Record {runTag: $run}) DETACH DELETE n", parameters={"run": run})


# ---- the flag ----------------------------------------------------------------------------------------------------------------


async def make_app(p: Neo4jProvider, org: str, connector: str, run: str) -> None:
    """The connector instance the backfill and the parked walks go through (a record on a connector with no app is not walked)."""
    await p.client.execute_query(f"CREATE (n:{collection_to_label('apps')}) SET n = $a", parameters={"a": {"id": connector, "orgId": org, "runTag": run}})


def record(key: str, org: str, connector: str, status: str, run: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"id": key, "orgId": org, "connectorId": connector, "indexingStatus": status, "recordName": key, "externalRecordId": key,
            "recordType": "FILE", "origin": "CONNECTOR", "createdAtTimestamp": 1, "runTag": run, **extra}


async def flag_of(p: Neo4jProvider, key: str) -> Any:  # noqa: ANN401
    rows = await p.client.execute_query("MATCH (n:Record {id: $k}) RETURN n.parkedWhileOff AS f", parameters={"k": key})
    return rows[0]["f"]


async def test_the_flag_is_set_by_every_kind_of_park_write_and_cleared_by_every_write_that_leaves_it(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    keys = [f"r{i}-{run}" for i in range(6)]
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [record(k, org, connector, "QUEUED", run) for k in keys]})
    try:
        with for_org(org, job="test"):
            # a plain field write (update_node: indexing_main, connector_off_events, record.py)
            await neo.update_node(keys[0], "records", {"indexingStatus": OFF, "reason": CONNECTOR_OFF, "processingStartedAt": None})
            assert await flag_of(neo, keys[0]) is True
            # the connector-disable statement (entity.py)
            await neo.reset_indexing_status_for_connector(connector, OFF, only_statuses=["QUEUED"], reason=CONNECTOR_OFF)
            assert [await flag_of(neo, k) for k in keys[1:]] == [True] * 5
            # an AUTO_INDEX_OFF with another reason is not a turn-off park
            await neo.update_node(keys[1], "records", {"indexingStatus": OFF, "reason": "filtered out"})
            assert await flag_of(neo, keys[1]) is None
            # the turn-on re-queue (a conditional multi-row field write), the status statement, and the compare-and-set
            await neo.update_nodes_fields_if_match("records", [(keys[0], {"indexingStatus": "QUEUED", "reason": None}, {"indexingStatus": OFF, "reason": CONNECTOR_OFF})])
            assert await flag_of(neo, keys[0]) is None
            await neo.reset_indexing_status_for_connector(connector, "NOT_STARTED", only_statuses=[OFF])
            assert [await flag_of(neo, k) for k in keys[2:]] == [None] * 4
            # parked again, then a write that does not name the status or reason keeps the flag
            await neo.reset_indexing_status_for_connector(connector, OFF, reason=CONNECTOR_OFF)
            await neo.update_node(keys[3], "records", {"webUrl": "https://x"})
            assert await flag_of(neo, keys[3]) is True
    finally:
        await neo.client.execute_query("MATCH (n:Record {runTag: $run}) DETACH DELETE n", parameters={"run": run})


async def test_the_parked_walk_filters_on_the_flag_once_the_fleet_is_clean_and_then_costs_its_page_whatever_else_carries_a_reason(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector, other = f"org-{run}", f"conn-{run}", f"other-{run}"
    # records parked before the flag existed (reason, no flag), and a mass of failed records that carry a reason and are not parked
    await make_app(neo, org, connector, run)
    parked = [record(f"p{i:04d}-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF) for i in range(250)]
    failed = [record(f"f{i:05d}-{run}", org, other, "FAILED", run, reason="x" * 240) for i in range(20_000)]
    for start in range(0, len(failed), 10_000):
        await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": failed[start:start + 10_000]})
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": parked})
    try:
        neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
        await neo.ensure_schema()
        await neo.client.execute_query("CALL db.awaitIndexes(120)")
        walked: list[str] = []
        after = ""
        with for_org(org, job="test"):
            while True:
                page = await neo.get_documents_paginated(
                    "records", limit=100, filters={"connectorId": connector, "indexingStatus": OFF, "reason": CONNECTOR_OFF, "orgId": org},
                    sort_field="_key", raise_on_error=True, after_key=after)
                walked += [d["_key"] for d in page]
                if len(page) < 100:
                    break
                after = page[-1]["_key"]
        assert walked == sorted(d["id"] for d in parked), "the flag was backfilled and the walk is complete and in key order"
        assert await neo.client.execute_query("MATCH (n:Record {runTag: $r}) WHERE n.parkedWhileOff = true RETURN count(n) AS c", parameters={"r": run}) == [{"c": 250}]
        await settle(neo)
        async with Captured(neo) as cap:
            with for_org(org, job="test"):
                await neo.get_documents_paginated(
                    "records", limit=100, filters={"connectorId": connector, "indexingStatus": OFF, "reason": CONNECTOR_OFF, "orgId": org},
                    sort_field="_key", raise_on_error=True, after_key="p0100-" + run)
        hits, ops, plan = await cap.profile("MATCH (n:Record)")
        assert not (SCANS & set(ops)) and "Record(connectorId, indexingStatus, parkedWhileOff, id)" in plan, plan
        assert "USING INDEX SEEK" in cap.statements[-1][0], "the walk's statement carries the hint"
        assert hits < 1500, hits       # 100 rows and their properties; the 20,000 failed rows are not read
        # the flag index holds only the parked rows: the 20,000 failed ones are in none of its entries
        rows = await neo.client.execute_query("MATCH (n:Record {runTag: $r}) WHERE n.parkedWhileOff IS NOT NULL RETURN count(n) AS c", parameters={"r": run})
        assert rows == [{"c": 250}]
    finally:
        await neo.client.execute_query("MATCH (n:Record {runTag: $r}) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS", parameters={"r": run})


async def test_without_a_clean_fleet_the_walk_still_filters_on_the_reason_and_no_flag_is_backfilled(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [record(f"p{i}-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF) for i in range(5)]})
    try:
        neo.fleet_verdict = UnknownFleet()
        neo._parked_flag_ready = False
        with for_org(org, job="test"):
            page = await neo.get_documents_paginated(
                "records", limit=100, filters={"connectorId": connector, "indexingStatus": OFF, "reason": CONNECTOR_OFF, "orgId": org},
                sort_field="_key", raise_on_error=True, after_key="")
        assert len(page) == 5
        assert await neo.client.execute_query("MATCH (n:Record {runTag: $r}) WHERE n.parkedWhileOff IS NOT NULL RETURN count(n) AS c", parameters={"r": run}) == [{"c": 0}]
    finally:
        await neo.client.execute_query("MATCH (n:Record {runTag: $r}) DETACH DELETE n", parameters={"r": run})


async def test_every_status_writer_clears_the_flag_compare_and_set_restore_and_the_refused_reason_alone(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    keys = [f"c{i}-{run}" for i in range(3)]
    rows = [record(k, org, connector, OFF, run, reason=CONNECTOR_OFF, parkedWhileOff=True) for k in keys]
    rows[2].update({"isDeleted": True, "deleteBatchId": f"b-{run}"})
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": rows})
    try:
        with for_org(org, job="test"):
            assert await neo.compare_and_set_indexing_status([keys[0]], OFF, "QUEUED") == [keys[0]]
            assert await flag_of(neo, keys[0]) is None, "compare_and_set_indexing_status leaves the park"
            assert await neo.restore_records([{"id": keys[2], "set": {"indexingStatus": "NOT_STARTED"}}], f"b-{run}") == [keys[2]]
            assert await flag_of(neo, keys[2]) is None, "restore_records leaves the park"
            assert await flag_of(neo, keys[1]) is True
            with pytest.raises(ValueError, match="with its status"):
                await neo.update_node(keys[1], "records", {"reason": CONNECTOR_OFF})
    finally:
        await neo.client.execute_query("MATCH (n:Record {runTag: $run}) DETACH DELETE n", parameters={"run": run})


async def test_a_member_below_the_generation_that_joins_later_turns_the_flag_read_back_to_the_reason(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    await make_app(neo, org, connector, run)
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [record(f"a{i}-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF) for i in range(3)]})

    async def walk() -> list[str]:
        out, after = [], ""
        with for_org(org, job="test"):
            while True:
                page = await neo.get_documents_paginated(
                    "records", limit=100, filters={"connectorId": connector, "indexingStatus": OFF, "reason": CONNECTOR_OFF, "orgId": org},
                    sort_field="_key", raise_on_error=True, after_key=after)
                out += [d["_key"] for d in page]
                if len(page) < 100:
                    return out
                after = page[-1]["_key"]

    try:
        neo._parked_flag_ready = False
        neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
        assert len(await walk()) == 3 and neo._parked_flag_ready
        neo.fleet_verdict = Fleet(0)           # an older member joins, and parks a record the old way: a reason, no flag
        await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(f"z-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF)})
        assert f"z-{run}" in await walk(), "the read follows the verdict, not what the process once saw"
        assert not neo._parked_flag_ready
        neo.fleet_verdict = Fleet(SCHEMA_GENERATION)       # clean again: the backfill runs again and flags what the older member parked
        assert f"z-{run}" in await walk()
        assert await flag_of(neo, f"z-{run}") is True
    finally:
        await neo.client.execute_query("MATCH (n:Record {runTag: $r}) DETACH DELETE n", parameters={"r": run})


class FleetThatTurnsOlder:
    """Answers the generation `clean` times, then 0: a member joins while the start is running."""

    def __init__(self, clean: int) -> None:
        self.clean, self.calls = clean, 0

    async def oldest_schema_generation(self) -> int | None:
        self.calls += 1
        return SCHEMA_GENERATION if self.calls <= self.clean else 0


@pytest.mark.parametrize("clean", [len(GATED)])
async def test_a_verdict_that_turns_older_during_the_start_retires_nothing_in_that_pass(neo: Neo4jProvider, clean: int) -> None:
    neo.fleet_verdict = UnknownFleet()
    assert await neo.ensure_schema()
    await create_retired(neo)
    fleet = FleetThatTurnsOlder(clean)
    neo.fleet_verdict = fleet
    assert await neo.ensure_schema()
    have = await indexes(neo)
    kept = [n for n in OLD if n in have]
    assert len(kept) in (0, len(OLD)), f"a partial retirement: kept {kept}"
    assert len(kept) == len(OLD), "the verdict was older when it was read again before the drops: nothing is retired"
    # A member that joins after that read, between two DROP statements, cannot be excluded by the guard: the loop re-reads before each DROP and
    # stops at the first refusal (unit test), and the fleet's admission has to refuse an older member once a retirement has run.


async def test_a_drop_that_fails_is_logged_and_the_rest_of_the_start_and_the_other_drops_go_on(neo: Neo4jProvider, caplog: pytest.LogCaptureFixture) -> None:
    from app.services.graph_db.neo4j.index_retirement import drop_retired

    neo.fleet_verdict = UnknownFleet()
    assert await neo.ensure_schema()
    await create_retired(neo)
    real = neo.client.execute_query

    async def flaky(query: str, parameters: dict[str, Any] | None = None, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        if query.startswith("DROP INDEX block_org_qualified_name"):
            raise RuntimeError("lock timeout")
        return await real(query, parameters, *a, **k)

    neo.client.execute_query = flaky
    try:
        dropped = await drop_retired(neo.client, list(RETIRED_INDEXES), logger, Fleet(SCHEMA_GENERATION))
    finally:
        neo.client.execute_query = real
    assert "block_org_qualified_name" not in dropped and len(dropped) == len(OLD) - 1
    assert "block_org_qualified_name" in await indexes(neo)


async def test_a_parked_record_read_back_has_no_flag_and_its_document_writes_back_under_strict_validation(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector, key = f"org-{run}", f"conn-{run}", f"p-{run}"
    await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(key, org, connector, OFF, run, reason=CONNECTOR_OFF, parkedWhileOff=True)})
    try:
        with for_org(org, job="test"):
            document = await neo.get_document(key, "records")
            assert document is not None and "parkedWhileOff" not in document
            assert await flag_of(neo, key) is True, "the stored node still carries it"
            document.pop("runTag")          # the cleanup tag of this test, not a record property
            document["recordName"] = "renamed"
            await neo.batch_upsert_nodes([document], "records")
            assert await flag_of(neo, key) is True
    finally:
        await neo.client.execute_query("MATCH (n:Record {runTag: $r}) DETACH DELETE n", parameters={"r": run})


class ProfilingBackfill:
    """Runs the backfill's statements under PROFILE (they still write) and adds up their db hits."""

    def __init__(self, provider: Neo4jProvider) -> None:
        self.provider, self.hits, self.statements, self._run = provider, 0, 0, provider.client.execute_query

    async def __aenter__(self) -> ProfilingBackfill:
        async def spy(query: str, parameters: dict[str, Any] | None = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if "SET n.parkedWhileOff" not in query:
                return await self._run(query, parameters, *args, **kwargs)
            async with self.provider.client.driver.session(database=self.provider.client.database) as session:
                result = await session.run("PROFILE " + query, parameters or {})
                rows = await result.data()
                summary = await result.consume()

            def walk(node: dict[str, Any]) -> int:
                return int(node.get("dbHits") or 0) + sum(walk(c) for c in node.get("children", []))

            self.hits += walk(summary.profile)
            self.statements += 1
            return rows

        self.provider.client.execute_query = spy
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.provider.client.execute_query = self._run


async def test_the_flag_backfill_reads_each_off_record_once_whatever_the_batch_count(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    parked, filtered = 50_000, 50_000
    app = {"id": connector, "orgId": org, "name": "c", "isActive": True, "runTag": run}
    await neo.client.execute_query(f"CREATE (n:{collection_to_label('apps')}) SET n = $a", parameters={"a": app})
    for start in range(0, parked, 10_000):
        await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [
            record(f"p{i:06d}-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF) for i in range(start, start + 10_000)]})
    for start in range(0, filtered, 10_000):
        await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [
            record(f"f{i:06d}-{run}", org, connector, OFF, run) for i in range(start, start + 10_000)]})
    try:
        await settle(neo)
        async with ProfilingBackfill(neo) as profiled:
            await neo._backfill_parked_flag()
        assert await neo.client.execute_query("MATCH (n:Record {runTag: $r}) WHERE n.parkedWhileOff = true RETURN count(n) AS c", parameters={"r": run}) == [{"c": parked}]
        assert profiled.statements >= parked // 5000
        # Each of the 100,000 AUTO_INDEX_OFF rows is read a handful of times: a pass that rescanned what it had flagged reads ~1.8 million
        assert profiled.hits < 100_000 * 5, profiled.hits      # 450,021 measured; the rescanning pass: 1,225,011
    finally:
        await neo.client.execute_query("MATCH (n {runTag: $r}) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS", parameters={"r": run})


class LatchingFleet:
    """A fleet source that reports what its members did, in order, and records that it was settled."""

    def __init__(self, *answers: int | None | Exception) -> None:
        self.answers, self.settled = list(answers), 0

    async def oldest_schema_generation(self) -> int | None:
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def settle(self) -> None:
        self.settled += 1


async def test_an_older_member_seen_once_pins_the_reason_read_until_a_backfill_has_run_and_settles_the_source(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    await neo.client.execute_query(f"CREATE (n:{collection_to_label('apps')}) SET n = $a", parameters={"a": {"id": connector, "orgId": org, "runTag": run}})
    await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(f"a-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF)})
    try:
        neo.fleet_verdict = fleet = LatchingFleet(SCHEMA_GENERATION)
        assert await neo._parked_flag_in_use() and fleet.settled == 1 and await flag_of(neo, f"a-{run}") is True
        # an older member joins, parks one record without the flag, and the source reports it once: the read leaves the flag
        await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(f"b-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF)})
        neo.fleet_verdict = fleet = LatchingFleet(0, SCHEMA_GENERATION)
        assert not await neo._parked_flag_in_use()
        assert await flag_of(neo, f"b-{run}") is None
        # the next clean answer backfills it (and tells the source), whatever the member did meanwhile
        assert await neo._parked_flag_in_use() and fleet.settled == 1
        assert await flag_of(neo, f"b-{run}") is True
        # a verdict that cannot be read changes nothing
        neo.fleet_verdict = LatchingFleet(RuntimeError("members unreadable"))
        assert await neo._parked_flag_in_use()
    finally:
        await neo.client.execute_query("MATCH (n {runTag: $r}) DETACH DELETE n", parameters={"r": run})


async def test_after_the_reason_index_is_retired_no_verdict_sends_a_read_to_it(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    await neo.client.execute_query(f"CREATE (n:{collection_to_label('apps')}) SET n = $a", parameters={"a": {"id": connector, "orgId": org, "runTag": run}})
    await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(f"a-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF)})
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    await neo.ensure_schema()
    assert "record_parked_while_off" not in await indexes(neo)
    try:
        for verdict in (LatchingFleet(RuntimeError("unreadable")), LatchingFleet(None), LatchingFleet(0)):
            neo.fleet_verdict, neo._parked_flag_ready, neo._reason_index_retired = verdict, False, False
            with for_org(org, job="test"):
                page = await neo.get_documents_paginated(
                    "records", limit=100, filters={"connectorId": connector, "indexingStatus": OFF, "reason": CONNECTOR_OFF},
                    sort_field="_key", raise_on_error=True, after_key="")
            assert [d["_key"] for d in page] == [f"a-{run}"], "the walk reads by the flag, not by the retired index"
    finally:
        await neo.client.execute_query("MATCH (n {runTag: $r}) DETACH DELETE n", parameters={"r": run})


async def test_the_backfill_writes_only_rows_that_need_the_flag_and_a_held_row_delays_nothing_else(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    await make_app(neo, org, connector, run)
    parked = [record(f"p{i:04d}-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF) for i in range(1200)]
    held = record(f"h-{run}", org, connector, OFF, run)              # AUTO_INDEX_OFF from the indexing filters: no reason, not ours to write
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [*parked, held]})
    try:
        async with neo.client.driver.session(database=neo.client.database) as session:
            tx = await session.begin_transaction()
            await (await tx.run("MATCH (n:Record {id: $k}) SET n.touched = true", k=held["id"])).consume()       # a writer holds that row's lock
            try:
                assert await asyncio.wait_for(neo._backfill_parked_flag(batch=500, write_batch=100), 20) is True
            finally:
                await tx.rollback()
        flagged = await neo.client.execute_query("MATCH (n:Record {runTag: $r}) WHERE n.parkedWhileOff = true RETURN count(n) AS c", parameters={"r": run})
        assert flagged == [{"c": 1200}]
        async with ProfilingBackfill(neo) as profiled:
            await neo._backfill_parked_flag()
        assert profiled.statements == 0, "a second pass writes nothing: no statement sets the flag"
    finally:
        await neo.client.execute_query("MATCH (n {runTag: $r}) DETACH DELETE n", parameters={"r": run})


async def test_a_batch_held_by_a_writer_fails_alone_and_the_pass_reports_it_incomplete(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    await make_app(neo, org, connector, run)
    rows = [record(f"p{i:04d}-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF) for i in range(300)]
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": rows})
    try:
        async with neo.client.driver.session(database=neo.client.database) as session:
            tx = await session.begin_transaction()
            await (await tx.run("MATCH (n:Record {id: $k}) SET n.touched = true", k=rows[0]["id"])).consume()
            try:
                complete = await asyncio.wait_for(neo._backfill_parked_flag(batch=500, write_batch=100), 60)
            finally:
                await tx.rollback()
        assert complete is False
        flagged = await neo.client.execute_query("MATCH (n:Record {runTag: $r}) WHERE n.parkedWhileOff = true RETURN count(n) AS c", parameters={"r": run})
        assert flagged == [{"c": 200}], "only the held row's batch of 100 was left"
    finally:
        await neo.client.execute_query("MATCH (n {runTag: $r}) DETACH DELETE n", parameters={"r": run})


async def test_an_older_member_that_stays_up_after_the_retirement_costs_one_backfill_per_walk_not_one_per_page(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    await make_app(neo, org, connector, run)
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [
        record(f"p{i:04d}-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF, parkedWhileOff=True) for i in range(250)]})
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    await neo.ensure_schema()
    assert "record_parked_while_off" not in await indexes(neo)
    backfills = 0
    real = neo._backfill_parked_flag

    async def counting(*a: Any, **k: Any) -> bool:  # noqa: ANN401
        nonlocal backfills
        backfills += 1
        return await real(*a, **k)

    try:
        neo.fleet_verdict, neo._parked_flag_ready, neo._backfilled_at = Fleet(0), False, None
        neo._backfill_parked_flag = counting
        after, seen = "", 0
        with for_org(org, job="test"):
            while True:
                page = await neo.get_documents_paginated(
                    "records", limit=50, filters={"connectorId": connector, "indexingStatus": OFF, "reason": CONNECTOR_OFF},
                    sort_field="_key", raise_on_error=True, after_key=after)
                seen += len(page)
                if len(page) < 50:
                    break
                after = page[-1]["_key"]
        assert seen == 250 and backfills == 1, backfills
    finally:
        neo._backfill_parked_flag = real
        await neo.client.execute_query("MATCH (n {runTag: $r}) DETACH DELETE n", parameters={"r": run})


async def parked_keys(neo: Neo4jProvider, org: str, connector: str) -> list[str]:
    with for_org(org, job="test"):
        page = await neo.get_documents_paginated(
            "records", limit=500, filters={"connectorId": connector, "indexingStatus": OFF, "reason": CONNECTOR_OFF},
            sort_field="_key", raise_on_error=True, after_key="")
    return sorted(d["_key"] for d in page)


async def test_records_a_rolled_back_member_parks_after_the_retirement_stay_visible(neo: Neo4jProvider) -> None:
    """The reason index is retired; an older member (a rolled-back pod) then parks records with a reason and no flag. Every walk while it is
    up, and every walk after the fleet is clean again, returns them."""
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    await make_app(neo, org, connector, run)
    await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(f"a-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF)})
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    await neo.ensure_schema()
    assert "record_parked_while_off" not in await indexes(neo)
    try:
        neo.fleet_verdict, neo._parked_flag_ready, neo._backfilled_at = Fleet(SCHEMA_GENERATION - 1), False, None
        neo._reason_index_retired, neo._reason_index_checked_until, neo._older_member_seen = False, 0.0, False
        assert await parked_keys(neo, org, connector) == [f"a-{run}"]
        await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(f"b-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF)})
        assert await parked_keys(neo, org, connector) == [f"a-{run}", f"b-{run}"], "a walk while the older member is up"
        await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(f"c-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF)})
        neo.fleet_verdict = Fleet(SCHEMA_GENERATION)        # the older member leaves
        assert await parked_keys(neo, org, connector) == [f"a-{run}", f"b-{run}", f"c-{run}"], "the first walk with the fleet clean again"
        assert await flag_of(neo, f"c-{run}") is True
    finally:
        await neo.client.execute_query("MATCH (n {runTag: $r}) DETACH DELETE n", parameters={"r": run})


async def test_a_reason_index_an_older_member_recreates_is_read_again_and_not_latched_away(neo: Neo4jProvider) -> None:
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    await neo.ensure_schema()
    assert "record_parked_while_off" not in await indexes(neo)
    try:
        neo._reason_index_retired, neo._reason_index_checked_until, neo._parked_flag_ready, neo._backfilled_at = False, 0.0, False, None
        neo.fleet_verdict = Fleet(SCHEMA_GENERATION - 1)
        assert await neo._parked_flag_in_use(), "the index is retired: the flag read serves"
        assert neo._reason_index_retired
        # The older member starts and re-creates the reason index it needs; while it is up, the reason read has its index again.
        await neo.client.execute_query("CREATE INDEX record_parked_while_off IF NOT EXISTS FOR (n:Record) ON (n.connectorId, n.indexingStatus, n.reason, n.id)")
        await neo.client.execute_query("CALL db.awaitIndexes(60)")
        neo._reason_index_checked_until = 0.0
        assert not await neo._parked_flag_in_use(), "the reason read has its index again"
        assert not neo._reason_index_retired, "the retired state follows the store while an older member is up"
    finally:
        neo.fleet_verdict = UnknownFleet()
        await neo.ensure_schema()


async def test_an_incomplete_backfill_is_tried_again_at_the_next_walk_and_not_on_every_page(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector = f"org-{run}", f"conn-{run}"
    await make_app(neo, org, connector, run)
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [
        record(f"p{i:04d}-{run}", org, connector, OFF, run, reason=CONNECTOR_OFF, parkedWhileOff=True) for i in range(150)]})
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    await neo.ensure_schema()
    attempts = 0
    real = neo._backfill_parked_flag

    async def held(*a: Any, **k: Any) -> bool:  # noqa: ANN401
        nonlocal attempts
        attempts += 1
        neo._backfill_failed = {connector}          # what the real pass records when a held row fails a batch of this connector
        return False

    async def walk() -> int:
        after, seen = "", 0
        with for_org(org, job="test"):
            while True:
                page = await neo.get_documents_paginated(
                    "records", limit=50, filters={"connectorId": connector, "indexingStatus": OFF, "reason": CONNECTOR_OFF},
                    sort_field="_key", raise_on_error=True, after_key=after)
                seen += len(page)
                if len(page) < 50:
                    return seen
                after = page[-1]["_key"]

    try:
        neo._backfill_parked_flag = held
        neo.fleet_verdict = Fleet(0)                             # an older member is up, and the reason index is gone: the flag read serves
        neo._parked_flag_ready, neo._backfill_pending, neo._reason_index_retired, neo._backfilled_at = False, None, False, None
        assert await walk() == 150
        assert attempts == 1, f"the three pages of one walk repeated a pass that a held row stopped: {attempts}"
        assert await walk() == 150
        assert attempts == 2, "the next walk tries again"
    finally:
        neo._backfill_parked_flag = real
        neo.fleet_verdict = UnknownFleet()
        await neo.client.execute_query("MATCH (n {runTag: $r}) DETACH DELETE n", parameters={"r": run})
        await neo.ensure_schema()


async def test_a_walk_while_an_older_member_is_up_backfills_only_the_walked_connector(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, mine, other = f"org-{run}", f"conn-a-{run}", f"conn-b-{run}"
    await make_app(neo, org, mine, run)
    await make_app(neo, org, other, run)
    await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [
        record(f"o{i:03d}-{run}", org, other, OFF, run, reason=CONNECTOR_OFF) for i in range(200)]})
    await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(f"a0-{run}", org, mine, OFF, run, reason=CONNECTOR_OFF)})
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    await neo.ensure_schema()
    asked: list[object] = []
    real = neo.client.execute_query

    async def watching(query: str, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        params = k.get("parameters") or (a[0] if a else None) or {}
        if "RETURN a.id AS id" in query:
            asked.append("<every connector>")          # the listing of the apps a pass over all of them starts with
        elif "n.connectorId = $connector" in query and "connector" in params:
            asked.append(params["connector"])
        return await real(query, *a, **k)

    try:
        neo.fleet_verdict, neo._parked_flag_ready, neo._backfilled_at = Fleet(SCHEMA_GENERATION - 1), False, None
        neo._reason_index_retired, neo._reason_index_checked_until, neo._older_member_seen = False, 0.0, False
        assert await parked_keys(neo, org, mine) == [f"a0-{run}"]       # the first walk meets the older member and backfills every connector
        neo.client.execute_query = watching
        await neo.client.execute_query("CREATE (n:Record) SET n = $r", parameters={"r": record(f"a1-{run}", org, mine, OFF, run, reason=CONNECTOR_OFF)})
        asked.clear()
        assert await parked_keys(neo, org, mine) == [f"a0-{run}", f"a1-{run}"]
        assert not any(x in (other, "<every connector>") for x in asked), f"more than the walked connector's rows were read for this walk: {asked}"
        assert mine in asked, "the walked connector was backfilled"
    finally:
        neo.client.execute_query = real
        neo.fleet_verdict = UnknownFleet()
        await neo.client.execute_query("MATCH (n {runTag: $r}) DETACH DELETE n", parameters={"r": run})
        await neo.ensure_schema()


async def test_a_held_row_in_one_connector_costs_that_connector_not_a_pass_over_every_connector(neo: Neo4jProvider) -> None:
    """The first walk's backfill reads every connector once; a row held in one of them leaves only that connector pending, retried at the
    start of its own walks."""
    run = uuid.uuid4().hex[:8]
    org = f"org-{run}"
    held, others = f"conn-a-{run}", [f"conn-b-{run}", f"conn-c-{run}"]
    for connector in (held, *others):
        await make_app(neo, org, connector, run)
        await neo.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": [
            record(f"{connector}-{i:03d}", org, connector, OFF, run, reason=CONNECTOR_OFF) for i in range(60)]})
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    await neo.ensure_schema()
    real = neo.client.execute_query
    listings = 0
    reads: list[str] = []

    async def watching(query: str, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        nonlocal listings
        params = k.get("parameters") or (a[0] if a else None) or {}
        if "RETURN a.id AS id" in query:
            listings += 1
        elif "n.connectorId = $connector" in query and "connector" in params:
            reads.append(params["connector"])
        if "SET n.parkedWhileOff = true" in query and any(str(i).startswith(held) for i in params.get("ids", [])):
            raise RuntimeError("a row of this connector is held by a writer")
        return await real(query, *a, **k)

    async def walk(connector: str) -> None:
        with for_org(org, job="test"):
            await neo.get_documents_paginated(
                "records", limit=500, filters={"connectorId": connector, "indexingStatus": OFF, "reason": CONNECTOR_OFF},
                sort_field="_key", raise_on_error=True, after_key="")

    try:
        neo.fleet_verdict, neo._parked_flag_ready, neo._backfilled_at = Fleet(0), False, None
        neo._reason_index_retired, neo._reason_index_checked_until, neo._backfill_pending = False, 0.0, None
        neo.client.execute_query = watching
        await walk(others[0])
        assert listings == 1 and neo._backfill_pending == {held}, (listings, neo._backfill_pending)
        reads.clear()
        for _ in range(3):
            for walked in (others[0], others[1]):
                reads.clear()
                await walk(walked)
                assert set(reads) <= {walked}, f"a walk of {walked} read another connector's rows: {reads}"
        assert listings == 1, "no later walk repeats the pass over every connector"
        reads.clear()
        await walk(held)
        assert set(reads) == {held}, f"only the connector that failed is retried: {reads}"
        # While one connector stays pending, what the older member parks on the others is still found by their own walks.
        await real("CREATE (n:Record) SET n = $r", parameters={"r": record(f"{others[1]}-late", org, others[1], OFF, run, reason=CONNECTOR_OFF)})
        with for_org(org, job="test"):
            page = await neo.get_documents_paginated(
                "records", limit=500, filters={"connectorId": others[1], "indexingStatus": OFF, "reason": CONNECTOR_OFF},
                sort_field="_key", raise_on_error=True, after_key="")
        assert f"{others[1]}-late" in [d["_key"] for d in page], "a row the older member parked on a connector that is not pending is invisible"
    finally:
        neo.client.execute_query = real
        neo.fleet_verdict = UnknownFleet()
        await neo.client.execute_query("MATCH (n {runTag: $r}) DETACH DELETE n", parameters={"r": run})
        await neo.ensure_schema()


async def test_the_retired_check_is_asked_once_per_window_and_only_a_retirement_latches(neo: Neo4jProvider) -> None:
    neo.fleet_verdict = UnknownFleet()
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    asks = 0
    real = neo.client.execute_query

    async def counting(query: str, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        nonlocal asks
        asks += query.startswith("SHOW INDEXES YIELD name, state WHERE name IN")
        return await real(query, *a, **k)

    neo.client.execute_query = counting
    try:
        neo._reason_index_retired, neo._reason_index_checked_until = False, 0.0
        for _ in range(6):
            assert not await neo._reason_index_gone()
        assert asks == 1, "six pages under an unretired index ask once"
        # a manual drop of the reason index with no online replacement does not latch
        await real("DROP INDEX record_parked_flag IF EXISTS")
        await real("DROP INDEX record_parked_while_off IF EXISTS")
        neo._reason_index_checked_until = 0.0
        assert not await neo._reason_index_gone() and not neo._reason_index_retired
    finally:
        neo.client.execute_query = real
        neo.fleet_verdict = UnknownFleet()
        await neo.ensure_schema()
