"""NS1 on a real Neo4j: the retirement guard, each drop's plan, and the parkedWhileOff flag.

Runs in backend-matrix on the Neo4j leg (NEO4J_IT_URI); the ArangoDB and PostgreSQL stores keep their indexes (the Block diet there waits for
the review's R-2 and R-4), and the flag is a Neo4j index key only.
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import ProgressStatus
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
NEW = ["block_connector_name_folded", "record_parked_flag"]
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


async def settle(p: Neo4jProvider) -> None:
    """What a store that has been up for a while has and a bulk load has not yet: statistics for the planner."""
    await p.client.execute_query("CALL db.awaitIndexes(120)")
    await p.client.execute_query("CALL db.resampleOutdatedIndexes()")
    await p.client.execute_query("CALL db.clearQueryCaches()")


async def profile(p: Neo4jProvider, query: str, **params: Any) -> tuple[int, list[str], str]:  # noqa: ANN401
    async with p.client.driver.session(database=p.client.database) as session:
        summary = await (await session.run("PROFILE " + query, params)).consume()
    ops: list[str] = []

    def walk(node: dict[str, Any]) -> int:
        ops.append(str(node["operatorType"]).split("@")[0])
        return int(node.get("dbHits") or 0) + sum(walk(c) for c in node.get("children", []))

    plan = summary.profile
    return walk(plan), ops, str(plan["args"].get("string-representation", ""))


# ---- the guard on the real store ----------------------------------------------------------------------------------------------------


async def test_an_unknown_or_older_fleet_keeps_every_index_and_a_clean_one_retires_them_and_they_stay_retired(neo: Neo4jProvider) -> None:
    for verdict in (UnknownFleet(), Fleet(SCHEMA_GENERATION - 1)):
        neo.fleet_verdict = verdict
        assert await neo.ensure_schema()
        have = await indexes(neo)
        assert all(name in have for name in OLD), [n for n in OLD if n not in have]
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


async def test_the_symbol_lookup_of_a_file_and_the_name_lookup_read_by_index_after_the_drops_whatever_the_label_holds(neo: Neo4jProvider) -> None:
    run = uuid.uuid4().hex[:8]
    org, connector, group = f"org-{run}", f"conn-{run}", f"grp-{run}"
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    await neo.client.execute_query("CALL db.awaitIndexes(60)")
    await neo.ensure_schema()
    try:
        await seed_blocks(neo, org, connector, f"small-{run}", group, 12, run)
        b5 = "MATCH (b:Block) WHERE b.orgId = $o AND b.recordId = $r AND b.connectorId = $c RETURN b"
        small, ops_small, _ = await profile(neo, b5, o=org, r=f"small-{run}", c=connector)
        await seed_blocks(neo, org, connector, f"big-{run}", group, 20_000, run)
        await settle(neo)
        again, ops, plan = await profile(neo, b5, o=org, r=f"small-{run}", c=connector)
        assert not (SCANS & set(ops)) and "Block(recordId)" in plan, plan
        assert again <= small + 20, ("B5 grew with the label", small, again)
        # B6, the name lookup: the index without the orgId prefix is chosen, and a seek costs the rows of the name
        b6 = "MATCH (b:Block) WHERE b.orgId = $o AND b.connectorId = $c AND b.nameFolded = $n RETURN b ORDER BY b.id LIMIT 100"
        hits, ops6, plan6 = await profile(neo, b6, o=org, c=connector, n="name3")
        assert not ({"NodeByLabelScan", "AllNodesScan"} & set(ops6)) and "Block(connectorId, nameFolded)" in plan6, plan6
        assert hits < 400, hits
    finally:
        await neo.client.execute_query("MATCH (n:Block {runTag: $run}) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS", parameters={"run": run})


async def test_the_resolve_of_a_symbol_still_finds_it_by_name_inside_the_file(neo: Neo4jProvider) -> None:
    from app.agents.actions.code_graph import ops

    run = uuid.uuid4().hex[:8]
    org, connector, group, record = f"org-{run}", f"conn-{run}", f"grp-{run}", f"rec-{run}"
    await seed_blocks(neo, org, connector, record, group, 12, run)
    try:
        rows = await neo.get_nodes_by_filters(collection="blocks", filters={"orgId": org, "recordId": record, "connectorId": connector}, raise_on_error=True)
        assert [r for r in rows if r.get("qualifiedName") == "method:Q7"][:1], "the symbol is among the file's blocks"
        assert ops._BLOCKS == "blocks"
    finally:
        await neo.client.execute_query("MATCH (n:Block {runTag: $run}) DETACH DELETE n", parameters={"run": run})


async def test_the_channel_lookup_that_187_was_thought_to_serve_has_an_index_without_it(neo: Neo4jProvider) -> None:
    neo.fleet_verdict = Fleet(SCHEMA_GENERATION)
    await neo.ensure_schema()
    assert "record_message_channel" not in await indexes(neo)
    # neo4j_provider.py: MATCH (r:Record {connectorId: $connector_id, externalGroupId: $channel_id})
    _, ops, plan = await profile(neo, "MATCH (r:Record {connectorId: $c, externalGroupId: $g}) RETURN r", c="c", g="g")
    assert "NodeIndexSeek" in ops and not ({"NodeByLabelScan", "AllNodesScan"} & set(ops)), plan


# ---- the flag ----------------------------------------------------------------------------------------------------------------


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
        query = ("MATCH (n:Record) WHERE n.connectorId = $c AND n.indexingStatus = $s AND n.parkedWhileOff = $f AND n.id > $a AND n.orgId = $o "
                 "WITH n ORDER BY n.connectorId, n.indexingStatus, n.parkedWhileOff, n.id LIMIT 100 RETURN n")
        await settle(neo)
        hits, ops, plan = await profile(neo, query, c=connector, s=OFF, f=True, a="", o=org)
        assert not (SCANS & set(ops)) and "Record(connectorId, indexingStatus, parkedWhileOff, id)" in plan, plan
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
