"""the connector enumeration of a 1M-record flat connector, in the smallest container the memory wrapper accepts.

Needs NEO4J_SMALL_IT_URI: a Neo4j started through deployment/docker-compose/neo4j/memory-entrypoint.sh in a container of the smallest size it
accepts (``l_min`` of its dry run), and for the cost gates NEO4J_BIG_IT_URI: one in an 8 GiB container (the per-transaction cap grows
with the container, so there the single statement the walk replaced still fits at 1M). ``ENUM_MEM_RECORDS`` (default 1,000,000)
sizes the connector. Its records look like a connector's (UUID ids and virtual record ids, the three source dates): what a
statement holds a row, and so whether the store refuses it, is measured on them.

* the walk returns every record inside the small container (``test_the_walk_returns_every_record_...``);
* the single statement the walk replaced is refused there with the per-transaction cap's MemoryLimitExceeded, and the server keeps
  answering afterwards: it is not restarted by a heap OOM (``test_negative_control_...`` runs first, the walk runs again after it);
* cost, the regime that matters (1M flat records, where the single statement is refused in the default-sized container). The walk
  goes down only where check_access can climb back up (the hierarchy edge beside the inheritance edge, the child's rule), so its
  unpaged time is held against CHECKED, a single statement doing that same check, not against LEGACY, which does none: LEGACY stays
  the memory negative control and the paged baseline.
  - Store reads (``test_the_walks_unpaged_children_read_costs_...``), the regression detector: PROFILE of the children statement the
    provider sends, at most 12 store reads a child. Measured 11.0 (the unchecked single statement reads 10; the walk read 17 before it
    read a parent's hierarchy children as a set). Exact on any host.
  - Wall time, tripwires on a host whose load moves them: where the walk is not paged (``big``, 8 GiB) at most 1.5x CHECKED, measured
    0.96-1.07x at 1M records on a loaded host (8.4-8.9 s against 8.3-8.8 s); where it is paged (``small``) at most 5x LEGACY timed at
    8 GiB, measured 2.6-3.1x (16.0-16.6 s against 5.5-6.2 s). Paged is a measurement, not a derived
    bound: each page re-reads the parent's candidates from the start of the relationship chain, so P pages cost about (P + 1) / 2 reads
    of the hub; a cursor that does not re-expand the hub (a keyset walk) would remove the factor.
* memory a row, against the estimates the statements are sized by (``_ENUMERATION_ROW_BYTES``, ``_ENUMERATION_PAGE_BYTES``): the unpaged
  children read and the first page of a dated paged read each hold at most 0.9x their estimate (PROFILE's tracked memory; measured
  246 B of 440 and 476 B of 540), and no statement of the walk, plain or dated, in either container, is refused for memory.
* a parent with more children than a statement holds is read as its child ids and then its children by id (``_CYPHER_WALK_CHILD_IDS``,
  ``_CYPHER_WALK_BY_ID``), which reads each child a fixed number of times however many pages it takes. The paged read it replaced
  (``_walk_ids_read`` off: the fallback) is kept under the page-estimate and cost gates above.
  - Store reads, exact on any host (``test_the_paged_walk_reads_...``): PROFILE of every statement the walk sends on the 1M world and
    on a 2M one, in the smallest container. Measured 20.5 a child, 23.5 with the dates, 12.5-13.5 on a parent whose children all fail
    the rule; the 2M walk reads within 5 % of the 1M one (the paged read's reads grew with the number of pages).
  - Memory: the ids statement holds at most 37 B an id (``_ENUMERATION_ID_BYTES``) at every size of its list, in particular 2^k + 1,
    where the list has just doubled; a children chunk holds at most 0.9x the unpaged estimate.
"""

from __future__ import annotations

import contextlib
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
BATCH = 5000  # records a statement writes: 20,000 rows as connectors write them exceed the smallest container's transaction cap
COST_RECORDS = RECORDS  # the cost is gated on the same 1M-record connector in both stores (a smaller one is not paged: it gates nothing)
COST_BUDGET = 1.5  # the walk's wall time over CHECKED's where the walk is not paged (8 GiB container)
# Where it is paged (the smallest container), over LEGACY's at 8 GiB: measured 2.6-3.1x at 1M records; a tripwire, not a bound.
PAGED_BUDGET = 5.0
FAILING_RECORDS = 200_000
BIG_WORLD = 2**21 + 2  # the big world has to pass 2^21 + 1, the last growth step of the ids list the gate names (32.8 B an id there)
IDS_READS = 21.5  # store reads a child of a paged parent read by its ids (PROFILE, every statement): 20.5 measured
IDS_READS_DATED = 24.5  # with the dates a timeline read carries: 23.5 measured
IDS_READS_FAILING = 14.5  # a parent whose children all fail the rule: 12.5-13.5 measured
IDS_SCALING = 1.05  # the walk of 2M children reads at most this much more a child than the walk of 1M (the paged read grew with its pages)
ID_BYTES = 37  # tracked bytes an id of the ids statement: ``_ENUMERATION_ID_BYTES``
READS_PER_CHILD = 12  # store reads a child of the walk's unpaged children read (PROFILE): 11 measured; 17 before the set plan

# The single statement the walk replaced: holds every node it passed and the whole result in one transaction. It checks no hierarchy.
LEGACY = """
MATCH (u:User {userId: $userId})-[:PERMISSION]->(seed:RecordGroup)
MATCH (seed)<-[:INHERIT_PERMISSIONS*0..50]-(r)
WITH DISTINCT r
WHERE r:Record AND r.connectorId = $connectorId AND (r.indexingStatus = 'COMPLETED' OR r.hasIndexedCopy = true)
  AND (r.isDeleted IS NULL OR r.isDeleted = false) AND r.virtualRecordId IS NOT NULL AND r.id IS NOT NULL
RETURN collect([r.virtualRecordId, r.id]) AS pairs
"""
# The same work as the walk on this world, in one statement: the seed's inheritance children that check_access can climb back from
# (the rule, the hierarchy edge beside the inheritance edge), the world's one level. The general form (a quantified path with the check
# on each hop) is refused by the 8 GiB container's transaction cap at 1M, even without DISTINCT: the reason the walk exists.
CHECKED = """
MATCH (u:User {userId: $userId})-[:PERMISSION]->(seed:RecordGroup)
MATCH (seed)<-[:INHERIT_PERMISSIONS]-(r)
WHERE NOT coalesce(r.isDeleted, false) AND coalesce(r.accessRule, 'OPEN') IN ['STRICT', 'OPEN']
  AND EXISTS { (seed)-[kh_wh:NODE_RELATION]->(r) WHERE kh_wh.relationshipType IN ['PARENT_CHILD', 'ATTACHMENT'] }
  AND r:Record AND r.connectorId = $connectorId AND (r.indexingStatus = 'COMPLETED' OR r.hasIndexedCopy = true)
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
            # rows as a connector writes them (UUID ids, the source dates): the page sizes and the refusals below are measured on them
            "CREATE (r:Record {id: randomUUID(), orgId: $o, connectorId: $c, origin: 'CONNECTOR', isDeleted: false, "
            "indexingStatus: 'COMPLETED', virtualRecordId: randomUUID(), sourceCreatedAtTimestamp: 1700000000000 + i, "
            "sourceLastModifiedTimestamp: 1700000500000 + i, sourceTimestampOrigin: 'source', itRun: $r})-[:INHERIT_PERMISSIONS]->(g) "
            # the walk goes down to a child only beside a hierarchy edge, as check_access climbs back up (_CYPHER_WALK_CHILDREN)
            "CREATE (g)-[:NODE_RELATION {relationshipType: 'PARENT_CHILD'}]->(r)",
            parameters={"g": w["group"], "a": start, "b": min(start + BATCH, records) - 1, "o": ORG, "c": w["app"], "r": run},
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
async def small_world_2m(small: Any) -> AsyncIterator[dict[str, str]]:  # noqa: ANN401
    async for w in _world(small, BIG_WORLD):
        yield w


@pytest.fixture(scope="module")
async def small_world_failing(small: Any) -> AsyncIterator[dict[str, str]]:  # noqa: ANN401
    """200,000 children of one parent, each with both edges, and each failing the walk's rule (deleted)."""
    async for w in _world(small, FAILING_RECORDS):
        await small.client.execute_query("MATCH (r:Record {itRun: $r}) CALL { WITH r SET r.isDeleted = true } IN TRANSACTIONS OF 5000 ROWS",
                                         parameters={"r": w["run"]})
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


async def _pairs(provider: Any, statement: str, w: dict[str, str]) -> list[list[str]]:  # noqa: ANN401
    rows = await provider.client.execute_query(statement, parameters={"userId": w["user"], "connectorId": w["app"]}, plain=True)
    return rows[0]["pairs"]


async def _single(provider: Any, w: dict[str, str]) -> None:  # noqa: ANN401
    assert len(await _pairs(provider, LEGACY, w)) == COST_RECORDS


async def _checked(provider: Any, w: dict[str, str]) -> None:  # noqa: ANN401
    assert len(await _pairs(provider, CHECKED, w)) == COST_RECORDS


async def _walked(provider: Any, w: dict[str, str]) -> None:  # noqa: ANN401
    assert len(await _walk(provider, w)) == COST_RECORDS


async def _best_time(run: Any) -> float:  # noqa: ANN401
    await run()  # warm: the store's files are read once
    return min([await _timed(run) for _ in range(2)])


class _Sent:
    """The statements a provider sends, with their parameters, and the ones the store refused for memory."""

    def __init__(self, provider: Any) -> None:  # noqa: ANN401
        self.provider, self.run, self.statements, self.refused = provider, provider.client.execute_query, [], 0

    def __enter__(self) -> _Sent:
        async def spy(query: str, *a: Any, **k: Any) -> Any:  # noqa: ANN401
            # a copy of the lists: the ids of a chunk are emptied in place once the statement is done
            self.statements.append((query, {n: list(v) if isinstance(v, list) else v for n, v in (k.get("parameters") or {}).items()}))
            try:
                return await self.run(query, *a, **k)
            except Exception as e:
                self.refused += "MemoryPoolOutOfMemoryError" in str(e) or "MemoryLimitExceeded" in str(e)
                raise

        self.provider.client.execute_query = spy
        return self

    def __exit__(self, *exc: object) -> None:
        self.provider.client.execute_query = self.run


async def test_the_walks_unpaged_children_read_costs_at_most_12_store_reads_a_child(big: Any, big_world: dict[str, str]) -> None:  # noqa: ANN401
    """The regression detector of the unpaged cost (the wall gate below is a tripwire): PROFILE of the children statement the provider
    sends on the gate world. Exact on any host. Before the set plan it read 17 a child; the unchecked single statement reads 10."""
    from app.services.graph_db.neo4j import neo4j_provider as np

    with _Sent(big) as sent:
        await _walked(big, big_world)
    query, params = next(s for s in sent.statements if np._CYPHER_WALK_CHILDREN in s[0])
    reads, memory = await _profiled(big, query, params)
    per_child = reads / COST_RECORDS
    print(f"enumeration reads, {COST_RECORDS} records, 8 GiB: {per_child:.2f} a child (budget {READS_PER_CHILD}); "
          f"{memory / COST_RECORDS:.0f} B a child (estimate {big._ENUMERATION_ROW_BYTES})")
    assert per_child <= READS_PER_CHILD, f"{per_child:.2f} store reads a child (budget {READS_PER_CHILD})"
    assert memory / COST_RECORDS <= 0.9 * big._ENUMERATION_ROW_BYTES


async def _profiled(provider: Any, query: str, params: dict[str, Any]) -> tuple[int, int]:  # noqa: ANN401
    """Store reads and the memory the transaction tracked (PROFILE's GlobalMemory) of one statement as the provider sent it."""
    async with provider.client.driver.session(database=provider.client.database) as session:
        result = await session.run("PROFILE " + query, params)
        await result.data()
        summary = await result.consume()

    def hits(plan: dict[str, Any]) -> int:
        return int(plan.get("dbHits") or 0) + sum(hits(c) for c in plan.get("children", []))

    return hits(summary.profile), int(summary.profile.get("args", {}).get("GlobalMemory") or 0)


async def test_a_paged_dated_read_holds_under_nine_tenths_of_the_page_estimate_a_candidate(small: Any, small_world: dict[str, str]) -> None:  # noqa: ANN401
    """The first page of the dated walk in the smallest container, PROFILEd as sent: the tracked memory a candidate stays under 0.9 x
    ``_ENUMERATION_PAGE_BYTES``, the figure the page is sized by (measured 476 B a candidate on these rows; 916 B before the set plan)."""
    from app.services.graph_db.neo4j import neo4j_provider as np

    small._walk_ids_read = False  # the paged read is the fallback of the ids read: its page estimate still sizes it
    try:
        with _Sent(small) as sent:
            await small._get_virtual_ids_for_connector(small_world["user"], ORG, small_world["app"], None, raise_on_error=True, with_dates=True)
    finally:
        vars(small).pop("_walk_ids_read", None)
    query, params = next(s for s in sent.statements if np._CYPHER_WALK_CHILD_PAGE in s[0])
    _, memory = await _profiled(small, query, params)
    per = memory / params["page"]
    print(f"enumeration memory, smallest container, dated page of {params['page']}: {per:.0f} B a candidate "
          f"(estimate {small._ENUMERATION_PAGE_BYTES})")
    assert per <= 0.9 * small._ENUMERATION_PAGE_BYTES


async def test_checked_is_the_walks_answer_where_children_are_refused(big: Any) -> None:  # noqa: ANN401
    """CHECKED is the cost gate's baseline only while it does the walk's work: on a small world with the children the walk refuses
    (inheritance only, a hierarchy edge of another type, a rule that stops inheritance, deleted) both return the same records."""
    gen = _world(big, 30)
    w = await gen.__anext__()
    try:
        q = big.client.execute_query
        for name, rel, props in (("inh-only", None, {}), ("sibling", "SIBLING", {}), ("restricted", "PARENT_CHILD", {"accessRule": "RESTRICTED"}),
                                 ("deleted", "PARENT_CHILD", {"isDeleted": True})):
            await q("MATCH (g:RecordGroup {id: $g}) UNWIND range(1, 5) AS i "
                    "CREATE (r:Record {id: $p + toString(i), orgId: $o, connectorId: $c, origin: 'CONNECTOR', isDeleted: false, "
                    "indexingStatus: 'COMPLETED', virtualRecordId: $p + toString(i) + '-vr', itRun: $r})-[:INHERIT_PERMISSIONS]->(g) SET r += $props "
                    "WITH g, r WHERE $rel IS NOT NULL CREATE (g)-[:NODE_RELATION {relationshipType: $rel}]->(r)",
                    parameters={"g": w["group"], "p": f"{w['run']}-{name}-", "o": ORG, "c": w["app"], "r": w["run"], "props": props, "rel": rel})
        walked = await _walk(big, w)
        assert len(walked) == 30
        assert sorted(map(tuple, await _pairs(big, CHECKED, w))) == sorted(walked.items())
        assert len(await _pairs(big, LEGACY, w)) == 30 + 5 + 5 + 5  # the unchecked statement returns the decoys the check refuses
    finally:
        with contextlib.suppress(StopAsyncIteration):
            await gen.__anext__()


async def test_cost_gate_where_the_walk_is_not_paged_it_is_within_1_5x_of_the_checked_single_statement(big: Any, big_world: dict[str, str]) -> None:  # noqa: ANN401
    """A tripwire: CHECKED (the walk's own work in one statement) and the walk, each its best of two after a warm run."""
    checked = await _best_time(lambda: _checked(big, big_world))
    with _Sent(big) as sent:
        new = min([await _timed(lambda: _walked(big, big_world)) for _ in range(2)])
        dated = await big._get_virtual_ids_for_connector(big_world["user"], ORG, big_world["app"], None, raise_on_error=True, with_dates=True)
    print(f"enumeration cost, {COST_RECORDS} records, 8 GiB: walk {new:.2f}s, checked single statement {checked:.2f}s "
          f"({new / checked:.2f}x, budget {COST_BUDGET}x)")
    assert len(dated) == COST_RECORDS
    assert sent.refused == 0, f"{sent.refused} statements refused for memory at 8 GiB: a children estimate is too small"
    assert new <= COST_BUDGET * checked, f"walk {new:.1f}s vs checked single statement {checked:.1f}s (budget {COST_BUDGET}x)"


async def test_cost_gate_a_1m_flat_connector_in_the_smallest_container_is_within_the_paged_budget(
    small: Any, small_world: dict[str, str], big: Any, big_world: dict[str, str]  # noqa: ANN401
) -> None:
    """The regime the walk exists for: the single statement is refused here (negative control above), so it is timed where it fits. No
    statement of the walk is refused for memory, with the dates a timeline read carries too: the page is sized to what the cap holds."""
    assert (await small.client.execute_query("RETURN 1 AS one", plain=True))[0]["one"] == 1
    old = await _best_time(lambda: _single(big, big_world))
    with _Sent(small) as sent:
        await _walked(small, small_world)  # warm
        new = min([await _timed(lambda: _walked(small, small_world)) for _ in range(2)])
        dated = await small._get_virtual_ids_for_connector(small_world["user"], ORG, small_world["app"], None, raise_on_error=True, with_dates=True)
    print(f"enumeration cost, {COST_RECORDS} records, smallest container: walk {new:.2f}s, single statement at 8 GiB {old:.2f}s ({new / old:.2f}x, budget {PAGED_BUDGET}x)")
    assert len(dated) == COST_RECORDS
    assert sent.refused == 0, f"{sent.refused} statements refused for memory: the page estimate (_ENUMERATION_PAGE_BYTES) is too small"
    assert new <= PAGED_BUDGET * old, f"walk {new:.1f}s vs single statement {old:.1f}s at 8 GiB (budget {PAGED_BUDGET}x)"


async def _ids_walk(provider: Any, w: dict[str, str], **kw: Any) -> list[tuple[str, dict[str, Any]]]:  # noqa: ANN401
    """The statements of the ids read the walk sends (the ids of the parent, then its children by id), as sent, with no statement refused."""
    from app.services.graph_db.neo4j import neo4j_provider as np

    with _Sent(provider) as sent:
        got = await provider._get_virtual_ids_for_connector(w["user"], ORG, w["app"], None, raise_on_error=True, **kw)
    assert len(got) > 0 and sent.refused == 0, f"{sent.refused} statements refused for memory"
    ids = [s for s in sent.statements if " AS ids" in s[0]]
    chunks = [s for s in sent.statements if np._CYPHER_WALK_BY_ID in s[0]]
    assert ids and chunks, "the parent was not read by its ids"
    return [*ids, *chunks]


async def _reads_a_child(provider: Any, statements: list[tuple[str, dict[str, Any]]], children: int) -> float:  # noqa: ANN401
    return sum([(await _profiled(provider, q, p))[0] for q, p in statements]) / children


async def test_the_paged_walk_reads_at_most_21_5_store_reads_a_child_and_as_many_at_2m(
    small: Any, small_world: dict[str, str], small_world_2m: dict[str, str]  # noqa: ANN401
) -> None:
    """The regression detector of the cost of a paged parent (PROFILE of every statement the walk sends, exact on any host): 20.5 reads a
    child plain, 23.5 with the dates, whatever the number of pages (the paged read's grew with it), in the smallest container."""
    per = {}
    for name, w, n, kw, budget in (("1M", small_world, RECORDS, {}, IDS_READS), ("1M dated", small_world, RECORDS, {"with_dates": True}, IDS_READS_DATED),
                                   ("2M", small_world_2m, BIG_WORLD, {}, IDS_READS), ("2M dated", small_world_2m, BIG_WORLD, {"with_dates": True}, IDS_READS_DATED)):
        per[name] = await _reads_a_child(small, await _ids_walk(small, w, **kw), n)
        print(f"ids read reads, {name}: {per[name]:.2f} a child (budget {budget})")
        assert per[name] <= budget, f"{name}: {per[name]:.2f} store reads a child (budget {budget})"
    assert per["2M"] <= IDS_SCALING * per["1M"], f"2M {per['2M']:.2f} a child against 1M {per['1M']:.2f}"
    assert per["2M dated"] <= IDS_SCALING * per["1M dated"]


async def test_a_paged_parent_whose_children_all_fail_the_rule_reads_at_most_14_5_store_reads_a_child(
    small: Any, small_world_failing: dict[str, str]  # noqa: ANN401
) -> None:
    """The accepted cost of the guard on a rule-failing crowd (a child failing the rule pays both edge tests before it): bounded."""
    from app.services.graph_db.common.inheritance_walk import WalkBounds

    small._enumeration_bounds = WalkBounds(frontier_chunk=1000, child_page=50_000)
    try:
        with _Sent(small) as sent:
            got = await _walk(small, small_world_failing)
        assert got == {}
        statements = [s for s in sent.statements if " AS ids" in s[0] or "UNWIND $nids" in s[0]]
        assert len(statements) > 2, "the parent was not read by its ids"
        per = await _reads_a_child(small, statements, FAILING_RECORDS)
    finally:
        small._enumeration_bounds = type(small)._enumeration_bounds
    print(f"ids read reads, {FAILING_RECORDS} failing children: {per:.2f} a child (budget {IDS_READS_FAILING})")
    assert per <= IDS_READS_FAILING


async def test_the_ids_statement_holds_at_most_37_bytes_an_id_at_every_size_of_its_list(small: Any, small_world_2m: dict[str, str]) -> None:  # noqa: ANN401
    """``collect`` grows its list by doubling, so its tracked memory steps up one element past a power of two (2^k + 1): measured there
    and at the whole parent, in the smallest container."""
    from app.services.graph_db.neo4j import neo4j_provider as np

    statements = await _ids_walk(small, small_world_2m)
    query, params = statements[0]
    assert " AS ids" in query and "LIMIT" not in query
    worst = 0.0
    for n in (2**19 + 1, 2**20 + 1, 2**21 + 1, BIG_WORLD):
        limited = query.replace("RETURN collect(id(r)) AS ids", "WITH r LIMIT $kh_n RETURN collect(id(r)) AS ids")
        assert limited != query
        reads, memory = await _profiled(small, limited, {**params, "kh_n": n})
        worst = max(worst, memory / n)
        print(f"ids statement, {n} ids: {memory / n:.1f} B an id (estimate {small._ENUMERATION_ID_BYTES}), {reads / n:.2f} reads an id")
        assert memory / n <= ID_BYTES
    assert small._ENUMERATION_ID_BYTES == ID_BYTES and np._CYPHER_WALK_CHILD_IDS in query
    assert worst > 0


async def test_a_children_chunk_holds_under_nine_tenths_of_the_estimate_it_is_sized_by(small: Any, small_world: dict[str, str]) -> None:  # noqa: ANN401
    """The children read by id, as the walk sends it, plain and dated: tracked memory a child under 0.9 x ``_ENUMERATION_ROW_BYTES`` (the
    unpaged estimate its chunk size comes from; dated, ``_ENUMERATION_DATED_ROW_BYTES``)."""
    from app.services.graph_db.neo4j import neo4j_provider as np

    for kw, estimate in (({}, small._ENUMERATION_ROW_BYTES), ({"with_dates": True}, small._ENUMERATION_DATED_ROW_BYTES)):
        statements = await _ids_walk(small, small_world, **kw)
        query, params = next(s for s in statements if np._CYPHER_WALK_BY_ID in s[0])
        _, memory = await _profiled(small, query, params)
        per = memory / len(params["nids"])
        print(f"children by id, smallest container{', dated' if kw else ''}: chunk of {len(params['nids'])}: {per:.0f} B a child (estimate {estimate})")
        assert per <= 0.9 * estimate
