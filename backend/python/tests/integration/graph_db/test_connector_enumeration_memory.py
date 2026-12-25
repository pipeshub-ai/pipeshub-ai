"""the connector enumeration of a 1M-record flat connector, in the smallest container the memory wrapper accepts.

Needs NEO4J_SMALL_IT_URI: a Neo4j started through deployment/docker-compose/neo4j/memory-entrypoint.sh in a container of the smallest size it
accepts (``l_min`` of its dry run), and for the cost gates NEO4J_BIG_IT_URI: one in an 8 GiB container (the per-transaction cap grows
with the container, so there the single statement the walk replaced still fits at 1M). ``ENUM_MEM_RECORDS`` (default 1,000,000)
sizes the connector.

* the walk returns every record inside the small container (``test_the_walk_returns_every_record_...``);
* the single statement the walk replaced is refused there with the per-transaction cap's MemoryLimitExceeded, and the server keeps
  answering afterwards: it is not restarted by a heap OOM (``test_negative_control_...`` runs first, the walk runs again after it);
* cost, the regime that matters (1M flat records, where the single statement is refused in the default-sized container).
  Where the walk's statements are not paged (``big``, 8 GiB) it takes at most 1.5x the single statement's wall time (measured 1.30x).
  Where they are paged (``small``) the walk takes about 4x the single statement timed at 8 GiB, measured: 12.5 s here against 3.3 s,
  and 14-16 s (4.26-4.29x) on a loaded host. That is a measurement, not a derived bound: each page re-reads the parent's children from the start
  of the relationship chain, so P pages cost about (P + 1) / 2 reads of the hub. PAGED_BUDGET (5x) is a regression tripwire, not a claim; a
  cursor that does not re-expand the hub (a keyset walk) would remove the factor. The claim: within 1.5x wherever the single statement
  fits in the same container; about 4x of it at 1M flat records in the smallest container.
"""

from __future__ import annotations

import os
import time
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# The module's own limit, as the CI job passes it: under pytest.ini's 30 s the cost gate is cut off while its walk still runs, and the
# module teardown then deletes the records under that walk, which reports a short count that is not the walk's.
pytestmark = [pytest.mark.integration, pytest.mark.perf, pytest.mark.asyncio(loop_scope="module"), pytest.mark.timeout(1500)]

ORG = "org-enum-mem"
RECORDS = int(os.environ.get("ENUM_MEM_RECORDS", "1000000"))
BATCH = 20000
COST_RECORDS = RECORDS  # the cost is gated on the same 1M-record connector in both stores (a smaller one is not paged: it gates nothing)
COST_BUDGET = 1.5  # the walk's wall time over the single statement's where the walk is not paged (8 GiB container)
# Where it is paged (the smallest container): measured 3.6-4.3x of the single statement at 8 GiB at 1M records; a tripwire, not a bound.
PAGED_BUDGET = 5.0

LEGACY = """
MATCH (u:User {userId: $userId})-[:PERMISSION]->(seed:RecordGroup)
MATCH (seed)<-[:INHERIT_PERMISSIONS*0..50]-(r)
WITH DISTINCT r
WHERE r:Record AND r.connectorId = $connectorId AND (r.indexingStatus = 'COMPLETED' OR r.hasIndexedCopy = true)
  AND (r.isDeleted IS NULL OR r.isDeleted = false) AND r.virtualRecordId IS NOT NULL AND r.id IS NOT NULL
RETURN collect([r.virtualRecordId, r.id]) AS pairs
"""


async def _provider(variable: str) -> AsyncIterator[Any]:
    uri = it_backends.endpoint(variable)
    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.utils.logger import create_logger

    logger = create_logger("connector_enumeration_memory_test")
    client = Neo4jClient(uri=uri, username="neo4j", password=os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass"), database="neo4j", logger=logger)
    if not await client.connect():
        it_backends.unavailable(variable, "connect returned False")
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger, p.client = logger, client
    yield p
    await client.disconnect()


async def _world(provider: Any, records: int = RECORDS) -> AsyncIterator[dict[str, str]]:  # noqa: ANN401
    run = uuid.uuid4().hex[:8]
    w = {"run": run, "user": f"{run}-uid", "app": f"{run}-app", "group": f"{run}-grp"}
    q = provider.client.execute_query
    await q("CREATE (:User {id: $k, userId: $u, orgId: $o, itRun: $r})", parameters={"k": f"{run}-u", "u": w["user"], "o": ORG, "r": run})
    await q("CREATE (:RecordGroup {id: $g, orgId: $o, connectorId: $c, itRun: $r})", parameters={"g": w["group"], "o": ORG, "c": w["app"], "r": run})
    await q("MATCH (u:User {id: $k}), (g:RecordGroup {id: $g}) CREATE (u)-[:PERMISSION {type: 'USER', role: 'READER'}]->(g)", parameters={"k": f"{run}-u", "g": w["group"]})
    for start in range(0, records, BATCH):
        await q(
            "MATCH (g:RecordGroup {id: $g}) UNWIND range($a, $b) AS i "
            "CREATE (r:Record {id: $p + toString(i), orgId: $o, connectorId: $c, origin: 'CONNECTOR', isDeleted: false, "
            "indexingStatus: 'COMPLETED', virtualRecordId: $p + toString(i) + '-vr', itRun: $r})-[:INHERIT_PERMISSIONS]->(g) "
            # The hierarchy edge a connector's save writes beside the inheritance edge: the walk takes a child only when it has both.
            "CREATE (g)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(r)",
            parameters={"g": w["group"], "a": start, "b": min(start + BATCH, records) - 1, "p": f"{run}-r", "o": ORG, "c": w["app"], "r": run},
        )
    yield w
    try:
        # The records first, 5000 a transaction, then the rest: deleting the group first is one transaction that deletes every
        # relationship it has, which the per-transaction cap refuses.
        for label in ("Record", ""):
            match = f"MATCH (n{':' + label if label else ''} {{itRun: $r}})"
            await q(f"{match} CALL {{ WITH n DETACH DELETE n }} IN TRANSACTIONS OF 5000 ROWS", parameters={"r": run})
    except Exception:  # the server may be down after a test that ended it; the job's container is discarded
        pass


@pytest.fixture(scope="module")
async def small() -> AsyncIterator[Any]:
    async for p in _provider("NEO4J_SMALL_IT_URI"):
        yield p


@pytest.fixture(scope="module")
async def small_world(small: Any) -> AsyncIterator[dict[str, str]]:  # noqa: ANN401
    async for w in _world(small):
        yield w


@pytest.fixture(scope="module")
async def big() -> AsyncIterator[Any]:
    async for p in _provider("NEO4J_BIG_IT_URI"):
        yield p


@pytest.fixture(scope="module")
async def big_world(big: Any) -> AsyncIterator[dict[str, str]]:  # noqa: ANN401
    async for w in _world(big, COST_RECORDS):
        yield w


async def _walk(provider: Any, w: dict[str, str]) -> dict[str, str]:  # noqa: ANN401
    return await provider._get_virtual_ids_for_connector(w["user"], ORG, w["app"], None, raise_on_error=True)


async def test_negative_control_the_single_statement_form_is_refused_by_the_transaction_cap(small: Any, small_world: dict[str, str]) -> None:  # noqa: ANN401
    """Runs first. The statement the walk replaced holds every node it passed and the whole result in one transaction: the
    per-transaction cap refuses it (MemoryLimitExceeded) and the server answers the next statement, with no restart."""
    with pytest.raises(Exception, match=r"(?i)db\.memory\.transaction\.max"):
        await small.client.execute_query(LEGACY, parameters={"userId": small_world["user"], "connectorId": small_world["app"]}, plain=True)
    assert (await small.client.execute_query("RETURN 1 AS one", plain=True))[0]["one"] == 1


async def test_the_walk_returns_every_record_within_the_small_containers_transaction_pool(small: Any, small_world: dict[str, str]) -> None:  # noqa: ANN401
    assert len(await _walk(small, small_world)) == RECORDS


async def test_a_split_the_walk_expects_is_not_logged_as_a_failed_query(small: Any, small_world: dict[str, str], caplog: pytest.LogCaptureFixture) -> None:  # noqa: ANN401
    """A page far above what the cap takes is refused and read in smaller statements: the answer is complete, nothing is a WARNING."""
    from app.services.graph_db.common.inheritance_walk import WalkBounds

    small._enumeration_bounds = WalkBounds(frontier_chunk=1000, child_page=2 * RECORDS)
    try:
        with caplog.at_level("DEBUG"):
            assert len(await _walk(small, small_world)) == RECORDS
    finally:
        small._enumeration_bounds = type(small)._enumeration_bounds
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR") and "db.query.failed" in r.getMessage()]


async def _timed(run: Any) -> float:  # noqa: ANN401
    start = time.monotonic()
    await run()
    return time.monotonic() - start


async def _single(provider: Any, w: dict[str, str]) -> None:  # noqa: ANN401
    rows = await provider.client.execute_query(LEGACY, parameters={"userId": w["user"], "connectorId": w["app"]}, plain=True)
    assert len(rows[0]["pairs"]) == COST_RECORDS


async def _walked(provider: Any, w: dict[str, str]) -> None:  # noqa: ANN401
    assert len(await _walk(provider, w)) == COST_RECORDS


async def _single_time(big: Any, big_world: dict[str, str]) -> float:  # noqa: ANN401
    await _single(big, big_world)  # warm: the store's files are read once
    return min([await _timed(lambda: _single(big, big_world)) for _ in range(2)])


async def test_cost_gate_where_the_walk_is_not_paged_it_is_within_1_5x_of_the_single_statement(big: Any, big_world: dict[str, str]) -> None:  # noqa: ANN401
    old = await _single_time(big, big_world)
    new = min([await _timed(lambda: _walked(big, big_world)) for _ in range(2)])
    print(f"enumeration cost, {COST_RECORDS} records, 8 GiB: walk {new:.2f}s, single statement {old:.2f}s ({new / old:.2f}x, budget {COST_BUDGET}x)")
    assert new <= COST_BUDGET * old, f"walk {new:.1f}s vs single statement {old:.1f}s (budget {COST_BUDGET}x)"


async def test_cost_gate_a_1m_flat_connector_in_the_smallest_container_is_within_the_paged_budget(
    small: Any, small_world: dict[str, str], big: Any, big_world: dict[str, str]  # noqa: ANN401
) -> None:
    """The regime the walk exists for: the single statement is refused here (negative control above), so it is timed where it fits."""
    assert (await small.client.execute_query("RETURN 1 AS one", plain=True))[0]["one"] == 1
    old = await _single_time(big, big_world)
    await _walked(small, small_world)  # warm
    new = min([await _timed(lambda: _walked(small, small_world)) for _ in range(2)])
    print(f"enumeration cost, {COST_RECORDS} records, smallest container: walk {new:.2f}s, single statement at 8 GiB {old:.2f}s ({new / old:.2f}x, budget {PAGED_BUDGET}x)")
    assert new <= PAGED_BUDGET * old, f"walk {new:.1f}s vs single statement {old:.1f}s at 8 GiB (budget {PAGED_BUDGET}x)"
