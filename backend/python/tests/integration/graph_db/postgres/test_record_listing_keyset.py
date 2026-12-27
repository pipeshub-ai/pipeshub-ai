"""A connector's record listing (``get_records_by_status``) on PostgreSQL: keyset pages that cost what they return.

The listing used to read the type of every record of the connector before it limited the page. These tests seed one connector
among others, walk it by ``after_key``, and gate the statement's plan by how many records it reads for a page at depth, not by time.
Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from tests.support import plan_gate

from .pg_support import OrgBound, StandInProvider, new_org
from .test_connector_stats_counts import NO_GRAPH_STATS, RESTORE_GRAPH, _admin
from .test_lookups import raw

if TYPE_CHECKING:
    from collections.abc import Coroutine

pytestmark = pytest.mark.integration

PAGE = 50
MINE, OTHER = 600, 600


async def _seed(p: OrgBound, connector: str, n: int, *, prefix: str, status_of=lambda i: "QUEUED" if i % 3 else "COMPLETED") -> list[str]:
    keys = [f"{prefix}{i:05d}" for i in range(n)]
    await p.batch_upsert_nodes([raw(p.org, k, connectorId=connector, indexingStatus=status_of(i)) for i, k in enumerate(keys)], "records")
    await p.batch_upsert_nodes([{"_key": k, "isFile": True, "extension": "txt", "mimeType": "text/plain"} for k in keys], "files")
    await p.batch_create_edges(
        [{"from_id": k, "from_collection": "records", "to_id": k, "to_collection": "files"} for k in keys], "isOfType")
    return keys


@pytest.fixture
async def world(pg_db) -> object:
    p = OrgBound(StandInProvider(logging.getLogger("x"), pg_db), new_org())
    mine = await _seed(p, "c1", MINE, prefix="m")
    await _seed(p, "c2", OTHER, prefix="o")
    return p, mine


async def _walk(p: OrgBound, statuses, **kw) -> list[str]:
    seen, after = [], None
    while page := await p.get_records_by_status(p.org, "c1", statuses, limit=PAGE, after_key=after, **kw):
        seen += [r.id for r in page]
        after = page[-1].id
    return seen


async def test_the_walk_returns_each_record_of_the_connector_once_in_id_order(world) -> None:
    p, mine = world
    assert await _walk(p, None) == sorted(mine)


async def test_a_status_filter_walk_returns_exactly_that_status(world) -> None:
    p, mine = world
    done = [k for i, k in enumerate(mine) if i % 3 == 0]
    assert await _walk(p, ["COMPLETED"]) == sorted(done)
    assert await _walk(p, ["COMPLETED", "QUEUED"]) == sorted(mine)
    assert await _walk(p, ["NOT_STARTED"]) == []


async def test_a_record_that_leaves_the_filter_during_the_walk_does_not_make_it_skip_a_neighbour(world) -> None:
    p, mine = world
    seen, after, moved = [], None, False
    while page := await p.get_records_by_status(p.org, "c1", ["QUEUED"], limit=PAGE, after_key=after):
        seen += [r.id for r in page]
        after = page[-1].id
        if not moved:   # the first page's records finish indexing while the walk is in progress
            moved = True
            await p.update_indexing_status_for_record_ids(seen[:], "COMPLETED")
    queued = sorted(k for i, k in enumerate(mine) if i % 3)
    assert seen == queued


async def _by_another_task(write: Coroutine[Any, Any, object]) -> None:
    """``write`` in a unit of its own while the listing's is open, as another worker's would be: a fresh context does not know the open one."""
    await asyncio.create_task(write, context=contextvars.Context())


@pytest.mark.parametrize("group", [None, "g1"], ids=["connector", "group"])
@pytest.mark.parametrize("in_transaction", [False, True], ids=["own-unit", "callers-transaction"])
async def test_a_record_saved_while_it_is_listed_is_listed_whole(pg_db, monkeypatch: pytest.MonkeyPatch, in_transaction: bool, group: str | None) -> None:
    """The listing reads the page's ids first, then the records. A save that commits in between changes a record and its type together, so the record
    is listed with both halves of one save: as it was when the listing began or, in a caller's transaction, which sees the save, as saved; one that
    the save took out of the filter is not listed there."""
    p = OrgBound(StandInProvider(logging.getLogger("x"), pg_db), new_org())

    async def save(version: str, status_of_b: str) -> None:
        for key, status in (("a", "QUEUED"), ("b", status_of_b), ("c", "QUEUED")):
            await p.batch_upsert_nodes([raw(p.org, key, recordGroupId="g1", indexingStatus=status, externalRevisionId=f"rev-{version}")], "records")
            await p.batch_upsert_nodes([{"_key": key, "isFile": True, "extension": "txt", "mimeType": "text/plain", "etag": f"etag-{version}"}], "files")
    await save("1", "QUEUED")
    await p.batch_create_edges([{"from_id": k, "from_collection": "records", "to_id": k, "to_collection": "files"} for k in "abc"], "isOfType")
    inner, saved = p._p, []
    original = inner._lrows

    async def save_after_the_first_read(sql: str, *args: object, **kw: object) -> list:
        rows = await original(sql, *args, **kw)
        if not saved:
            saved.append(sql)
            await _by_another_task(save("2", "COMPLETED"))
        return rows
    tid = await p.begin_transaction([], []) if in_transaction else None
    try:
        monkeypatch.setattr(inner, "_lrows", save_after_the_first_read)
        page = await p.get_records_by_status(p.org, "c1", ["QUEUED"], limit=PAGE, record_group_id=group, transaction=tid)
    finally:
        if tid:
            await p.rollback_transaction(tid)
    assert saved
    ids, version = ("ac", 2) if in_transaction else ("abc", 1)
    assert [(r.id, r.external_revision_id, r.etag) for r in page] == [(i, f"rev-{version}", f"etag-{version}") for i in ids]


@pytest.mark.parametrize("group", [None, "g1"], ids=["connector", "group"])
async def test_a_connector_that_is_busy_throughout_is_never_listed_as_idle(pg_db, monkeypatch: pytest.MonkeyPatch, group: str | None) -> None:
    """Each time the listing has read which records are being indexed, the next record starts and then that one finishes. At every moment one is being
    indexed, so an empty answer, for which the vector store's maintenance starts to rebuild, would be wrong."""
    p = OrgBound(StandInProvider(logging.getLogger("x"), pg_db), new_org())
    keys = [f"r{i}" for i in range(9)]
    await p.batch_upsert_nodes([raw(p.org, k, recordGroupId="g1", indexingStatus="IN_PROGRESS" if k == "r8" else "COMPLETED") for k in keys], "records")
    await p.batch_upsert_nodes([{"_key": k, "isFile": True, "extension": "txt", "mimeType": "text/plain"} for k in keys], "files")
    await p.batch_create_edges([{"from_id": k, "from_collection": "records", "to_id": k, "to_collection": "files"} for k in keys], "isOfType")
    inner, busy = p._p, keys[:]
    original = inner._lrows

    async def the_next_starts_after_each_read(sql: str, *args: object, **kw: object) -> list:
        rows = await original(sql, *args, **kw)
        await _by_another_task(p.update_indexing_status_for_record_ids([busy[-2]], "IN_PROGRESS"))
        await _by_another_task(p.update_indexing_status_for_record_ids([busy.pop()], "COMPLETED"))
        return rows
    monkeypatch.setattr(inner, "_lrows", the_next_starts_after_each_read)
    page = await p.get_records_by_status(p.org, "c1", ["IN_PROGRESS"], limit=1, record_group_id=group)
    assert [r.id for r in page] == ["r8"] and len(busy) < len(keys)


async def test_a_type_edge_whose_target_is_gone_takes_no_slot_of_a_page(world) -> None:
    """A record whose isOfType edge points at a node that no longer exists is not a typed record. It must not count toward the page's limit: a
    page that comes back short makes the walkers that stop on a short page end early."""
    p, mine = world
    ghosts = [f"a{i:05d}" for i in range(5)]       # ids that sort before every record of the world
    await p.batch_upsert_nodes([raw(p.org, k, connectorId="c1", indexingStatus="QUEUED") for k in ghosts], "records")
    await p.batch_create_edges(
        [{"from_id": k, "from_collection": "records", "to_id": f"gone-{k}", "to_collection": "files"} for k in ghosts], "isOfType")
    first = await p.get_records_by_status(p.org, "c1", None, limit=PAGE)
    assert len(first) == PAGE and not set(ghosts) & {r.id for r in first}
    assert await _walk(p, None) == sorted(mine)


async def test_an_offset_is_refused(world) -> None:
    p, _ = world
    with pytest.raises(ValueError, match="after_key"):
        await p.get_records_by_status(p.org, "c1", None, limit=PAGE, offset=PAGE)


def examined(plan: object, relation: str) -> int:
    """Rows the scans of ``relation`` examined: the rows they returned and the rows their filters removed, over every execution of the scan
    node (a scan run once that read the whole connector's edges counts its rows, where ``Actual Loops`` would count 1)."""
    return sum(
        n.get("Actual Loops", 1) * (n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0) + n.get("Rows Removed by Index Recheck", 0))
        for n in plan_gate.scans(plan, relation)
    )


async def _analyse_as_owner() -> None:
    """The statistics autovacuum keeps in a running store. A table freshly loaded has none (the partitions read ``reltuples = -1``), and the planner
    then probes the type edges by (org, collection) and filters on the record: a rescan of the org's type edges for each record. The login the test
    runs as does not own the tables, so its ANALYZE skips them: the owner's does it."""
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await admin.execute("ANALYZE graph.nodes; ANALYZE graph.edges")
    finally:
        await admin.close()


async def _beside(org: str, rows: int) -> None:
    """``rows`` type edges of another organisation in the partition that holds ``org``'s: what the store's other organisations left there. They decide how deep each
    index of the partition is, and with no statistics the depth is all that tells the planner one index from another."""
    admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        leaf = await admin.fetchval("SELECT tableoid::regclass::text FROM graph.edges WHERE org_id = $1 LIMIT 1", org)
        for _ in range(1000):          # an organisation id that hashes to the same partition: one in 16
            try:
                await admin.execute(f"INSERT INTO {leaf} (org_id, coll, from_coll, from_id, to_coll, to_id, doc) SELECT $1, 'isOfType', 'records', 'q' || g, 'files', 'q' || g, "
                                    "'{}'::jsonb FROM generate_series(1, $2::int) g", new_org(), rows)
                return
            except asyncpg.CheckViolationError:
                continue
        pytest.fail(f"no organisation id found for {leaf}")
    finally:
        await admin.close()


# ANALYZE changes the statistics every concurrent statement plans by: the case runs alone, as the folder's other plan gates do.
@pytest.mark.pg_table_lock
@pytest.mark.parametrize("group", [None, "g1"], ids=["connector", "group"])
@pytest.mark.parametrize("state", ["fresh-load-no-statistics", "org-not-known-to-the-statistics", "owner-analysed"])
async def test_a_deep_page_reads_the_types_of_its_own_records_only(pg_db, monkeypatch: pytest.MonkeyPatch, state: str, group: str | None) -> None:
    """Plan gate: a page reads the isOfType edges of its own records (by the record's key), never the org's type edges for each record, on a
    store just loaded (no statistics yet: the first minute after a bulk sync, before autovacuum has analysed), on one whose statistics are older than
    the org, and on one with statistics; whatever the store's other organisations hold beside it."""
    p = OrgBound(StandInProvider(logging.getLogger("x"), pg_db), new_org())
    try:
        if state == "org-not-known-to-the-statistics":
            other = OrgBound(StandInProvider(logging.getLogger("x"), pg_db), new_org())
            await _seed(other, "c1", MINE, prefix="m")
            await _analyse_as_owner()
        mine = await _seed(p, "c1", MINE, prefix="m")
        await _seed(p, "c2", OTHER, prefix="o")
        if group:
            await _admin(f"UPDATE graph.nodes SET doc = doc || jsonb_build_object('recordGroupId', '{group}') WHERE org_id = '{p.org}' AND coll = 'records'")
        # The org's other type edges: the gate is for a store of any size, so they are many enough that a rescan per record would show.
        await p.batch_create_edges(
            [{"from_id": f"x{i:05d}", "from_collection": "records", "to_id": f"x{i:05d}", "to_collection": "files"} for i in range(8000)], "isOfType")
        inner = p._p
        original = inner._lrows
        plans: list[object] = []

        async def spy(sql: str, *args: object, **kw: object) -> list:
            if "graph.get_records_by_status" in sql or "graph.listed_records" in sql:      # each statement as the listing sends it: its settings, its arguments
                (row,) = await original("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *args, **kw)
                plans.append(plan_gate.root(row[0]))
            return await original(sql, *args, **kw)
        monkeypatch.setattr(inner, "_lrows", spy)
        for beside in (0, 1000, 1000, 1000, 1000):
            if beside:
                await _beside(p.org, beside)
            # The state is set here: another test's ANALYZE leaves statistics that do not know this org, which is a state of its own.
            if state != "org-not-known-to-the-statistics":
                await (_analyse_as_owner() if state == "owner-analysed" else _admin(NO_GRAPH_STATS))
            plans.clear()
            page = await p.get_records_by_status(p.org, "c1", None, limit=PAGE, after_key=sorted(mine)[MINE // 2], record_group_id=group)
            assert [r.id for r in page] == sorted(mine)[MINE // 2 + 1:MINE // 2 + 1 + PAGE]
            assert len(plans) == 2      # the page's ids, then its records with their types
            # the type read stops at the first edge of a record: a few rows per record read (at least 100, whatever the page asked for), and not the
            # org's type edges for each record (920,000 for the same page when the index by target answered)
            edges = sum(examined(plan, "edges") for plan in plans)
            assert edges <= 8 * PAGE, f"{edges} edge rows examined for a page of {PAGE} (the org holds {MINE + 8000 + OTHER} type edges)"
            # a scan of a partition that holds none of the org's rows (never run, or run to find nothing) bounds nothing and costs nothing
            unbounded = [
                f"{n['Node Type']} on {n.get('Relation Name')}: {plan_gate.bounds(n)}" for plan in plans for n in plan_gate.scans(plan, "edges")
                if n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0) > 0 and not plan_gate.keyed(n, r"from_id")
            ]
            assert not unbounded, f"an edge read that is not bounded by the record it starts from: {unbounded}"
    finally:
        await _admin(RESTORE_GRAPH)


@pytest.mark.pg_table_lock
async def test_a_listing_of_a_few_waiting_records_does_not_read_the_whole_org(pg_db, monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan gate: the settings the type read runs under are its own. Under them the page of records walked every record of the org in key order for the few
    that wait, instead of reading those by the index of the waiting ones."""
    p = OrgBound(StandInProvider(logging.getLogger("x"), pg_db), new_org())
    waiting = await _seed(p, "c1", 2000, prefix="m", status_of=lambda i: "QUEUED" if i % 400 == 0 else "COMPLETED")
    try:
        await _analyse_as_owner()
        inner, plans = p._p, []
        original = inner._lrows

        async def spy(sql: str, *args: object, **kw: object) -> list:
            if "graph.get_records_by_status" in sql:
                (row,) = await original("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *args, **kw)
                plans.append(plan_gate.root(row[0]))
            return await original(sql, *args, **kw)
        monkeypatch.setattr(inner, "_lrows", spy)
        page = await p.get_records_by_status(p.org, "c1", ["QUEUED"], limit=PAGE)
        assert [r.id for r in page] == sorted(waiting)[::400]
        (plan,) = plans
        assert examined(plan, "nodes") <= PAGE, f"{examined(plan, 'nodes')} records examined for the {len(page)} that wait"
    finally:
        await _admin(RESTORE_GRAPH)


@pytest.mark.pg_table_lock
async def test_the_gate_refuses_a_plan_that_reads_every_type_edge_of_the_org(world) -> None:
    """Negative control: the rows-examined measure rejects a read that scans every type edge once, which a count of scan executions would pass."""
    p, _mine = world
    await _analyse_as_owner()

    async def explain(tx) -> str:
        return await tx._con.fetchval(
            "EXPLAIN (ANALYZE, FORMAT JSON) SELECT count(*) FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.to_id <> 'x'", p.org)
    plan = plan_gate.root(await p._q(explain, None))
    assert len(plan_gate.scans(plan, "edges")) == 1       # one execution of one scan: a count of executions sees nothing wrong
    assert examined(plan, "edges") > 3 * PAGE, "the bad plan was not seen as one"


async def test_a_run_of_records_with_no_type_is_skipped_and_every_page_is_full(world) -> None:
    p, mine = world
    untyped = [f"m00100x{j:03d}" for j in range(3 * PAGE)]
    await p.batch_upsert_nodes([raw(p.org, k, connectorId="c1", indexingStatus="QUEUED") for k in untyped], "records")
    first = await p.get_records_by_status(p.org, "c1", None, limit=PAGE, after_key=sorted(mine)[99])
    assert [r.id for r in first] == sorted(mine)[100:100 + PAGE]
    assert await _walk(p, None) == sorted(mine)


async def test_a_repeated_status_is_one_status_and_a_none_is_refused(world) -> None:
    p, mine = world
    assert await _walk(p, ["QUEUED", "QUEUED"]) == await _walk(p, ["QUEUED"])
    with pytest.raises(ValueError, match="None"):
        await p.get_records_by_status(p.org, "c1", [None], limit=PAGE)


async def test_a_multi_status_walk_over_keys_of_mixed_case_lists_each_record_once(pg_db) -> None:
    p = OrgBound(StandInProvider(logging.getLogger("x"), pg_db), new_org())
    keys = ["A1", "a2", "B3", "b4", "C5", "c6", "D7", "d8"]
    await p.batch_upsert_nodes([raw(p.org, k, connectorId="c1", indexingStatus="QUEUED" if i % 2 else "FAILED") for i, k in enumerate(keys)], "records")
    await p.batch_upsert_nodes([{"_key": k, "isFile": True, "extension": "txt", "mimeType": "text/plain"} for k in keys], "files")
    await p.batch_create_edges([{"from_id": k, "from_collection": "records", "to_id": k, "to_collection": "files"} for k in keys], "isOfType")
    for page in (1, 2, 3, 5):
        seen, after = [], None
        while rows := await p.get_records_by_status(p.org, "c1", ["QUEUED", "FAILED"], limit=page, after_key=after):
            seen += [r.id for r in rows]
            after = rows[-1].id
        assert sorted(seen) == sorted(keys) and len(seen) == len(set(seen)), (page, seen)
