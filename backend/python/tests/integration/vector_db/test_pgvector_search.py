"""The pgvector provider's dense search against the migrated schema, through PgBouncer; native and forced HNSW safe mode.

Run: KERNEL_TEST_PG_BINS=<pg bin> KERNEL_TEST_PGBOUNCER=<pgbouncer> pytest tests/integration/vector_db/test_pgvector_search.py -m integration
"""
from __future__ import annotations

import asyncio
import dataclasses
import uuid
from typing import TYPE_CHECKING

import pytest

from app.services.vector_db.models import (
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
    SparseVector,
    VectorPoint,
)
from app.services.vector_db.pgvector import dense, validate
from app.services.vector_db.pgvector.config import PgVectorConfig
from app.services.vector_db.pgvector.errors import (
    CollectionNotFoundError,
    OrgRequired,
    SearchBusy,
    SpaceMismatch,
)
from app.services.vector_db.pgvector.pgvector import PgVectorService
from app.services.vector_db.pgvector.scope import org_scope
from app.services.vector_db.pgvector.visibility import Scope
from tests.integration.db.conftest import cluster, env  # noqa: F401  (fixtures)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
A, B, C = "a" * 24, "b" * 24, "c" * 24
Q = [1.0, 0.0, 0.0, 0.0]


def pid(org: str, n: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pgvector-search/{org}/{n}"))


def point(org: str, n: int, vrid: str | None = None, *, conn: list[str] | None = None) -> VectorPoint:
    """Point ``n`` lies ``n`` steps away from the query ``Q``: the nearer, the smaller ``n``."""
    payload: dict = {"page_content": f"text {n}", "metadata": {"orgId": org, "virtualRecordId": vrid or f"r{n}", "blockId": f"b{n}", "embeddingModel": "p:m:4"}}
    if conn is not None:
        payload["connectorIds"] = conn
    return VectorPoint(id=pid(org, n), dense_vector=[1.0, n / 10, 0.0, 0.0], payload=payload)


def lexical(org: str, n: int, terms: tuple[int, ...], *, conn: list[str] | None = None) -> VectorPoint:
    p = point(org, n, conn=conn)
    return dataclasses.replace(p, sparse_vector=SparseVector(list(terms), [1.0] * len(terms)))


def lex(org: str, *terms: int, dense: bool = False, should: dict[str, list[str]] | None = None, **kw: object) -> HybridSearchRequest:
    return dataclasses.replace(req(org, should=should, **kw), dense_query=Q if dense else None, sparse_query=SparseVector(list(terms), [1.0] * len(terms)))


def req(org: str, *, should: dict[str, list[str]] | None = None, **kw: object) -> HybridSearchRequest:
    flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=org)], should=[FieldCondition(key=k, values=v) for k, v in (should or {}).items()])
    return HybridSearchRequest(dense_query=Q, filter=flt, **kw)  # type: ignore[arg-type]


@pytest.fixture(params=[False, True], ids=["native", "safe"])
async def store(request, env) -> AsyncIterator[PgVectorService]:  # noqa: F811
    port = env.start_bouncer()
    svc = await PgVectorService.create(PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"))
    if request.param:
        svc.pg_capabilities = dataclasses.replace(svc.pg_capabilities, hnsw_safe_mode=True)
    svc.env = env
    yield svc
    await svc.disconnect()


async def test_the_nearest_points_come_first_with_the_scores_of_a_one_leg_fusion_and_their_payload(store) -> None:
    await store.upsert_points("records", [point(A, n) for n in (5, 1, 9, 3, 7)])
    [hits] = await store.query_nearest_points("records", [req(A, limit=3)])
    assert [h.id for h in hits] == [pid(A, 1), pid(A, 3), pid(A, 5)]
    assert [h.score for h in hits] == [pytest.approx(1 / 2), pytest.approx(1 / 3), pytest.approx(1 / 4)]
    assert hits[0].payload["page_content"] == "text 1" and hits[0].payload["metadata"]["blockId"] == "b1" and all(h.degraded is None for h in hits)
    [bare] = await store.query_nearest_points("records", [req(A, limit=10, with_payload=False)])
    assert [h.id for h in bare] == [pid(A, n) for n in (1, 3, 5, 7, 9)] and all(h.payload == {} for h in bare)
    two = await store.query_nearest_points("records", [req(A, limit=1), req(A, limit=2)])
    assert [len(r) for r in two] == [1, 2]


async def test_a_search_sees_only_its_own_org(store) -> None:
    await store.upsert_points("records", [point(A, n) for n in (1, 2)])
    await store.upsert_points("records", [point(B, 1)])
    [a] = await store.query_nearest_points("records", [req(A, limit=10)])
    [b] = await store.query_nearest_points("records", [req(B, limit=10)])
    [c] = await store.query_nearest_points("records", [req(C, limit=10)])
    assert [h.id for h in a] == [pid(A, 1), pid(A, 2)] and [h.id for h in b] == [pid(B, 1)] and c == []


async def test_membership_filters_select_and_an_empty_accessible_list_finds_nothing(store) -> None:
    await store.upsert_points("records", [point(A, 1, conn=["c1"]), point(A, 2, conn=["c2"]), point(A, 3, conn=["c1", "c2"])])
    for should, want in (({"connectorIds": ["c1"]}, {1, 3}), ({"connectorIds": ["c2"]}, {2, 3}), ({"connectorIds": ["c9"]}, set()),
                         ({"connectorIds": []}, set()), ({"connectorIds": [], "recordGroupIds": [], "rootRecordGroupIds": []}, set()),
                         ({"metadata.virtualRecordId": ["r2"]}, {2}), ({"connectorIds": ["c9"], "metadata.virtualRecordId": ["r1"]}, {1})):
        [hits] = await store.query_nearest_points("records", [req(A, should=should, limit=10)])
        assert {h.id for h in hits} == {pid(A, n) for n in want}, should
    must = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), FieldCondition(key="metadata.virtualRecordId", values=["r1", "r3"])])
    [hits] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, filter=must, limit=10)])
    assert [h.id for h in hits] == [pid(A, 1), pid(A, 3)]
    kind = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), FieldCondition(key="metadata.blockId", value="b2")])
    [hits] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, filter=kind, limit=10)])
    assert [h.id for h in hits] == [pid(A, 2)]                                                           # a condition on a point column


async def test_the_all_connectors_check_answers_beside_the_search_within_its_own_budget_and_under_the_orgs_limit(store) -> None:
    """The check runs beside the searches: an all-connectors user is served with the arms until it answers, then without them, with
    the same points. Its budget is set in the unit of work and never above the unit's own timeout (which carries the org's limit)."""
    import asyncio

    await store.upsert_points("records", [point(A, 1, conn=["c1"]), point(A, 2, conn=["c2"]), point(A, 3, conn=["c1", "c2"])])
    every = {"connectorIds": ["c1", "c2"]}
    [first] = await store.query_nearest_points("records", [req(A, should=every, limit=10)])
    coll = (await store._catalog.require_collection("records")).collection_id
    for _ in range(100):
        with org_scope(A):
            found = await store._sizer.connectors(A, coll)
        if found is not None:
            break
        await asyncio.sleep(0.05)
    assert found == frozenset({"c1", "c2"})                                              # the check finished: not timed out, not refused
    [after] = await store.query_nearest_points("records", [req(A, should=every, limit=10)])
    assert [h.id for h in first] == [h.id for h in after] == [pid(A, n) for n in (1, 2, 3)]

    async def budget(tx) -> str:
        await tx.fetchval(dense._CHECK_BUDGET, 150)
        return await tx.fetchval("SELECT current_setting('statement_timeout')")
    with org_scope(A):
        assert await store._db.run(budget) == "150ms"
        lower = await store._db.run(budget, timeout_ms=40)
    assert lower.endswith("ms") and int(lower[:-2]) <= 40                                   # a unit's own lower limit is kept


async def test_a_search_that_gets_no_connection_in_time_is_busy_not_an_empty_answer(store) -> None:
    """Every pooled connection held elsewhere: the dense leg's tier and its degraded path both time out waiting for one. The search
    used to answer an empty list, which reads as "nothing matched"; it is busy, and answers once a connection is free."""
    await store.upsert_points("records", [point(A, n) for n in (1, 2, 3)])
    [warm] = await store.query_nearest_points("records", [req(A, limit=3)])          # the catalog and the sizing are cached now
    pool = store._db._pool
    held = [await pool.acquire() for _ in range(pool.get_max_size())]
    try:
        with pytest.raises(SearchBusy):                                               # without payload no later read fails instead
            await store.query_nearest_points("records", [req(A, limit=3, with_payload=False)])
    finally:
        for con in held:
            await pool.release(con)
    [again] = await store.query_nearest_points("records", [req(A, limit=3)])
    assert [h.id for h in warm] == [h.id for h in again] == [pid(A, n) for n in (1, 2, 3)]


async def test_deleted_points_are_not_found_and_the_refusals(store) -> None:
    await store.upsert_points("records", [point(A, n) for n in (1, 2, 3)])
    await store.delete_points("records", FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), FieldCondition(key="metadata.virtualRecordId", value="r1")]))
    [hits] = await store.query_nearest_points("records", [req(A, limit=10)])
    assert [h.id for h in hits] == [pid(A, 2), pid(A, 3)]
    with pytest.raises(OrgRequired):
        await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, filter=None)])
    with pytest.raises(OrgRequired):
        await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, filter=FilterExpression(must=[FieldCondition(key="metadata.kind", value="x")]))])
    with pytest.raises(SpaceMismatch):
        await store.query_nearest_points("records", [HybridSearchRequest(dense_query=[1.0, 0.0], filter=req(A).filter)])
    with pytest.raises(CollectionNotFoundError):
        await store.query_nearest_points("nope", [req(A)])
    with pytest.raises(ValueError, match="term id"):
        await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, sparse_query=SparseVector([2**32], [1.0]), filter=req(A).filter)])
    for bad in (SparseVector([], [1.0]), SparseVector([1, 2], [1.0])):                                       # unequal lengths: refused, as Qdrant refuses them
        for dq in (Q, None):
            with pytest.raises(ValueError, match="same length"):
                await store.query_nearest_points("records", [HybridSearchRequest(dense_query=dq, sparse_query=bad, filter=req(A).filter)])
    [hits] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, sparse_query=SparseVector([], []), filter=req(A).filter)])
    assert hits                                                                                              # an empty query has no lexical leg: the dense answer stands


async def test_every_tier_answers_the_same_nearest_points(store) -> None:
    await store.upsert_points("records", [point(A, n) for n in range(1, 31)])
    [exact] = await store.query_nearest_points("records", [req(A, limit=5)])
    search = dataclasses.replace(store._cfg.search, n_e0=2, n_own=1)                                       # nothing is small enough for the exact tier any more
    store._cfg = dataclasses.replace(store._cfg, search=search)
    store._sizer = dense.Sizer(store._db, search)
    [indexed] = await store.query_nearest_points("records", [req(A, limit=5)])
    assert [h.id for h in indexed] == [h.id for h in exact] == [pid(A, n) for n in range(1, 6)]


async def test_the_vector_index_tests_membership_on_the_point_row_with_the_answers_of_the_membership_rows(store) -> None:
    """The index tier tests a candidate's membership by the keys its row carries: no membership read per candidate (the probe's subplan
    never runs), the same answers as the exact tier and as the probe, through a membership change and for a row whose keys are unknown."""
    pts = [point(A, n, conn=[f"c{n % 3}"]) for n in range(1, 31)]
    await store.upsert_points("records", pts)
    member = {"connectorIds": ["c1"], "recordGroupIds": ["nothing"]}
    [exact] = await store.query_nearest_points("records", [req(A, should=member, limit=8)])
    assert [h.id for h in exact] == [pid(A, n) for n in range(1, 31) if n % 3 == 1][:8]
    search = dataclasses.replace(store._cfg.search, n_e0=2, n_own=1)                                       # the vector-index tier from here on
    store._cfg = dataclasses.replace(store._cfg, search=search)
    store._sizer = dense.Sizer(store._db, search)
    [indexed] = await store.query_nearest_points("records", [req(A, should=member, limit=8)])
    assert [h.id for h in indexed] == [h.id for h in exact]
    admin = await store.env.admin()
    try:
        space = await admin.fetchval("SELECT space_id FROM retrieval.org_spaces WHERE org_id = $1 AND role = 'active'", A)
        from app.services.vector_db.pgvector.visibility import scope_of
        q = dense.Query(A, 1, space, 4, "cosine", "[1,0,0,0]", scope_of(req(A, should=member).filter), 16)

        async def plan() -> str:
            await admin.execute(f"SET app.org_id = '{A}'")
            return "\n".join(r[0] for r in await admin.fetch("EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF) " + dense.index_sql(q), *q.args(16, 800)))
        def probes(shown: str) -> list[str]:
            return [line for line in shown.splitlines() if "Scan" in line and "group_members" in line]
        shown = await plan()
        assert probes(shown) and all("never executed" in line for line in probes(shown)), shown            # the per-candidate probe never runs
        moved = dataclasses.replace(pts[0], payload={**pts[0].payload, "connectorIds": ["c2"]})              # point 1 leaves c1
        await store.upsert_points("records", [moved])
        await admin.execute("UPDATE retrieval.points SET member_keys = NULL WHERE org_id = $1 AND point_id = $2", A, pid(A, 4))   # keys unknown
        shown = await plan()
        assert probes(shown) and not any("never executed" in line for line in probes(shown)), shown       # that row is probed
    finally:
        await admin.close()
    [after] = await store.query_nearest_points("records", [req(A, should=member, limit=8)])
    assert [h.id for h in after] == [pid(A, n) for n in range(2, 31) if n % 3 == 1][:8]


async def test_a_narrowing_list_bounds_the_candidate_count_by_its_own_groups(store) -> None:
    """A scope that admits 300 groups narrowed to one record: the count reads that record's group only (no membership row of the 300
    admitted ones), and counts what the admitted-groups form counts, with and without the narrowing."""
    from app.services.vector_db.pgvector.visibility import scope_of

    await store.upsert_points("records", [point(A, n, conn=["c0"]) for n in range(1, 301)])
    admin = await store.env.admin()
    try:
        space = await admin.fetchval("SELECT space_id FROM retrieval.org_spaces WHERE org_id = $1 AND role = 'active'", A)
        await admin.execute(f"SET app.org_id = '{A}'")

        def query(must: list[str] | None) -> dense.Query:
            flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A),
                                         *([FieldCondition(key="metadata.virtualRecordId", values=must)] if must else [])],
                                   should=[FieldCondition(key="connectorIds", values=["c0"])])
            return dense.Query(A, 1, space, 4, "cosine", "[1,0,0,0]", scope_of(flt), 16)

        narrowed = query(["r7", "r9", "nowhere"])
        assert await admin.fetchval(dense.count_sql(narrowed), *narrowed.args(1000)) == 2
        assert await admin.fetchval(dense.count_sql(query(None)), *query(None).args(1000)) == 300
        shown = "\n".join(r[0] for r in await admin.fetch("EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF) " + dense.count_sql(narrowed),
                                                       *narrowed.args(1000)))
        read = [line for line in shown.splitlines() if "Scan" in line and "group_members" in line and "never executed" not in line]
        assert read == [], shown                                         # no membership row read: the narrowing's groups, tested on the row
    finally:
        await admin.close()


async def test_a_long_narrowing_list_is_applied_once_by_the_join_not_again_in_every_groups_probe(store) -> None:
    """A list of 2,100 records (100 of them absent), in the whole org and under arms: each group's probe reads its own group by the join
    and never tests the whole list again, which is N x N work and runs a long list past the sizing budget (the plan shows which; a wall-clock bound would only add runner noise). The count is the one a plain
    query gives, the exact tier answers the nearest points of the list, and the vector-index tier answers points of the list only."""
    from app.services.vector_db.pgvector.visibility import scope_of

    n, absent = 2_000, 100
    await store.upsert_points("records", [point(A, i, conn=["c0"]) for i in range(1, n + 501)])
    vrids = [f"r{i}" for i in range(n + 500, 500, -1)] + [f"gone{i}" for i in range(absent)]      # points 501..2500 and ids with no point
    shoulds = ([], [FieldCondition(key="connectorIds", values=["c0"])])

    def narrowed(should: list[FieldCondition]) -> FilterExpression:
        return FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), FieldCondition(key="metadata.virtualRecordId", values=vrids)],
                                should=should)

    admin = await store.env.admin()
    try:
        await admin.execute("ANALYZE retrieval.points")      # as autovacuum would: an unanalysed table is planned on the wrong index
        space = await admin.fetchval("SELECT space_id FROM retrieval.org_spaces WHERE org_id = $1 AND role = 'active'", A)
        await admin.execute(f"SET app.org_id = '{A}'")
        truth = await admin.fetchval("SELECT count(*) FROM retrieval.points WHERE org_id = $1 AND space_id = $2 AND vrid = ANY($3::text[])",
                                     A, space, vrids)
        assert truth == n
        for should in shoulds:
            q = dense.Query(A, 1, space, 4, "cosine", "[1,0,0,0]", scope_of(narrowed(should)), 16)
            # The points scan in the lateral loop is reached by the group the join gives (group_key = unnest(...)); a test of the whole
            # list in that scan (group_key = ANY(list)) is the N x N shape. asyncpg's custom plan prints the array inline, hence its first id.
            shown = "\n".join(r[0] for r in await admin.fetch("EXPLAIN (COSTS OFF) " + dense.count_sql(q), *q.args(10 * n)))
            assert "ANY ('{r2500," not in shown and "(unnest('{r2500," in shown, shown
            assert await admin.fetchval(dense.count_sql(q), *q.args(10 * n)) == n, should
            [hits] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, filter=narrowed(should), limit=5)])
            assert [h.id for h in hits] == [pid(A, i) for i in range(501, 506)], should
    finally:
        await admin.close()
    search = dataclasses.replace(store._cfg.search, n_e0=2, n_own=1)                                       # the vector-index tier from here on
    store._cfg = dataclasses.replace(store._cfg, search=search)
    store._sizer = dense.Sizer(store._db, search)
    listed = {pid(A, i) for i in range(501, n + 501)}
    for should in shoulds:          # an approximate tier: which of the list it returns is its own choice, but never a point outside the list
        [hits] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, filter=narrowed(should), limit=5)])
        assert len(hits) == 5 and {h.id for h in hits} <= listed, ("index tier", should, [h.id for h in hits])


async def test_the_quantisation_check_stores_a_verdict_for_the_orgs_space(store) -> None:
    await store.upsert_points("records", [point(A, n) for n in range(1, 61)])
    assert await store.validate_space("records", C) is None                                               # an org with no space has nothing to check
    recall = await store.validate_space("records", A)
    assert recall is not None and recall >= 0.9
    conn = await store.env.admin()
    try:
        row = await conn.fetchrow("SELECT recall, samples FROM retrieval.space_checks WHERE org_id = $1", A)
    finally:
        await conn.close()
    assert row is not None and row["recall"] == pytest.approx(recall) and row["samples"] > 0


async def _index_query(store) -> tuple[dense.Query, int]:
    """A vector-index query of org A's space, as a search hands it to the quantisation check."""
    await store.upsert_points("records", [point(A, n) for n in range(1, 61)])
    coll = await store._catalog.require_collection("records")
    with org_scope(A):
        space = await store._catalog.active_space(A)
    return dense.Query(A, coll.collection_id, space.space_id, 4, "cosine", "[1,0,0,0]", Scope(), 20), space.space_id


async def test_four_search_processes_finding_the_check_due_run_it_once(store, monkeypatch) -> None:
    q, space_id = await _index_query(store)
    real, started = validate.bit_recall, []
    claim, barrier = validate.claim, asyncio.Barrier(4)

    async def counted(*args, **kw) -> float | None:
        started.append(1)
        return await real(*args, **kw)

    async def together(*args, **kw) -> bool:
        await asyncio.wait_for(barrier.wait(), 30)    # all four have read "due" before any claims
        return await claim(*args, **kw)

    monkeypatch.setattr(validate, "bit_recall", counted)
    monkeypatch.setattr(validate, "claim", together)
    dsn = store.env.dsn("query", store.env.start_bouncer())
    procs = [await PgVectorService.create(PgVectorConfig(dsn=dsn, pool_max=4, placement="none")) for _ in range(4)]
    try:
        await asyncio.gather(*(p._check_space(q, space_id, 60) for p in procs))
        assert len(started) == 1                       # one check for the install, not one per process
        await asyncio.gather(*(p._check_space(q, space_id, 60) for p in procs))
        assert len(started) == 1                       # its stored verdict is current: nobody checks again
        assert all(p._bq[(A, space_id)] for p in procs)
    finally:
        for p in procs:
            await p.disconnect()
    conn = await store.env.admin()
    try:
        row = await conn.fetchrow("SELECT recall, attempts, next_try_at FROM retrieval.space_checks WHERE org_id = $1", A)
    finally:
        await conn.close()
    assert row["recall"] >= 0.9 and row["attempts"] == 0 and row["next_try_at"] is None


async def test_a_claim_after_a_peer_stored_a_verdict_is_refused(store) -> None:
    q, space_id = await _index_query(store)
    t = store._cfg.search
    with org_scope(A):
        assert (await validate.load(store._db, t, A, space_id)).due     # this process read "due" ...
        await validate.save(store._db, A, space_id, 0.99, 5)             # ... a peer finished its check meanwhile ...
        assert await validate.claim(store._db, t, A, space_id) is None  # ... so this one does not scan again


async def test_a_claim_holds_for_as_long_as_its_check_can_run_whatever_the_back_off(store) -> None:
    q, space_id = await _index_query(store)
    t = dataclasses.replace(store._cfg.search, check_backoff_s=1.0)                  # the smallest back-off the setting allows
    with org_scope(A):
        assert await validate.claim(store._db, t, A, space_id) is not None
        await asyncio.sleep(1.2)                                         # past the back-off, while that check may still be scanning
        assert await validate.claim(store._db, t, A, space_id) is None


async def test_a_check_that_began_earlier_does_not_replace_a_newer_stored_verdict(store) -> None:
    q, space_id = await _index_query(store)
    t = store._cfg.search
    with org_scope(A):
        started = await validate.claim(store._db, t, A, space_id)        # a background check starts ...
        assert started
        await validate.save(store._db, A, space_id, 0.99, 5)             # ... a check on demand stores its verdict ...
        assert not await validate.save(store._db, A, space_id, 0.10, 5, started_at=started)   # ... the older one then is not stored
    conn = await store.env.admin()
    try:
        row = await conn.fetchrow("SELECT recall FROM retrieval.space_checks WHERE org_id = $1 AND space_id = $2", A, space_id)
    finally:
        await conn.close()
    assert row["recall"] == pytest.approx(0.99)


async def test_a_read_only_search_process_never_runs_the_check_and_keeps_the_stored_verdict(store, monkeypatch) -> None:
    q, space_id = await _index_query(store)
    real, started = validate.bit_recall, []

    async def counted(*args, **kw) -> float | None:
        started.append(1)
        return await real(*args, **kw)

    monkeypatch.setattr(validate, "bit_recall", counted)
    ro = await PgVectorService.create(PgVectorConfig(dsn=store.env.dsn("query") + "?default_transaction_read_only=on", pool_max=2, placement="none", pooler="none"))
    try:
        for _ in range(3):                            # every verdict_ttl_s of a long-lived process
            await ro._check_space(q, space_id, 60)
        assert started == []                           # no exact scan from a process that cannot record it
        assert await store.validate_space("records", A) >= 0.9         # a writable process stores a verdict ...
        await ro._check_space(q, space_id, 60)
        assert ro._bq[(A, space_id)] is True and started == [1]         # ... which the read-only one applies (that one check was validate_space's)
    finally:
        await ro.disconnect()


async def test_the_lexical_leg_ranks_by_terms_stays_in_its_org_and_honours_membership_and_deletes(store) -> None:
    await store.upsert_points("records", [lexical(A, 1, (10, 11, 12), conn=["c1"]), lexical(A, 2, (10, 11), conn=["c2"]), lexical(A, 3, (10,), conn=["c1"]),
                                          lexical(A, 4, (99,), conn=["c1"])])
    await store.upsert_points("records", [lexical(B, 1, (10, 11, 12))])
    [hits] = await store.query_nearest_points("records", [lex(A, 10, 11, 12, limit=10)])
    assert [h.id for h in hits] == [pid(A, 1), pid(A, 2), pid(A, 3)]                                    # more matching terms first; the term-less point is absent
    assert [h.score for h in hits] == [pytest.approx(1 / 2), pytest.approx(1 / 3), pytest.approx(1 / 4)] and hits[0].payload["page_content"] == "text 1"
    [c1] = await store.query_nearest_points("records", [lex(A, 10, 11, 12, should={"connectorIds": ["c1"]}, limit=10)])
    assert [h.id for h in c1] == [pid(A, 1), pid(A, 3)]
    [none] = await store.query_nearest_points("records", [lex(A, 10, should={"connectorIds": []}, limit=10)])
    assert none == []
    [other] = await store.query_nearest_points("records", [lex(C, 10, limit=10)])
    assert other == []
    await store.delete_points("records", FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), FieldCondition(key="metadata.virtualRecordId", value="r1")]))
    [after] = await store.query_nearest_points("records", [lex(A, 10, 11, 12, limit=10)])
    assert [h.id for h in after] == [pid(A, 2), pid(A, 3)]
    [one] = await store.query_nearest_points("records", [lex(A, 10, 11, 12, limit=1)])
    assert [h.id for h in one] == [pid(A, 2)]


async def test_a_hybrid_search_fuses_the_legs_and_a_condition_on_a_point_column_filters_the_lexical_leg(store) -> None:
    await store.upsert_points("records", [lexical(A, 1, (7,)), lexical(A, 2, (7, 8)), lexical(A, 5, (8,)), lexical(A, 9, (70,))])
    # dense order 1, 2, 5, 9; lexical order (terms 7 and 8) 2, then 1 and 5 (equal scores broken by point_sk), so 1 and 2 tie and go by id
    [hits] = await store.query_nearest_points("records", [dataclasses.replace(lex(A, 7, 8, dense=True, limit=10))])
    assert {h.id for h in hits} == {pid(A, n) for n in (1, 2, 5, 9)} and {h.id for h in hits[:2]} == {pid(A, 1), pid(A, 2)}
    assert [h.score for h in hits[:2]] == [pytest.approx(1 / 2 + 1 / 3)] * 2                              # points 1 and 2 are first in one leg, second in the other: the sum
    block = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), FieldCondition(key="metadata.blockId", value="b5")])
    [only] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=None, sparse_query=SparseVector([7, 8], [1.0, 1.0]), filter=block, limit=10)])
    assert [h.id for h in only] == [pid(A, 5)]                                                         # the extra condition is applied to the lexical rows


async def test_code_vector_scope_summary_leaves_a_code_files_unit_points_out_of_the_dense_and_the_lexical_leg(store) -> None:
    """``codeVectorScope: summary``: an exclusion on ``metadata.unitKind`` (not a column) narrows both legs. A code file's symbol, class and
    residue points carry a ``unitKind``; its summary and every other record's points do not, whatever their ``blockType`` (a point written
    before block types were recorded has none either): a point with no ``unitKind`` is kept, not dropped as a NULL comparison would."""
    from app.services.vector_db.code_scope import summary_only_for_code

    def kind(n: int, vrid: str, block_type: str | None, unit_kind: str | None = None) -> VectorPoint:
        p = lexical(A, n, (7,))
        meta = {**p.payload["metadata"], "virtualRecordId": vrid, **({"blockType": block_type} if block_type else {}),
                **({"unitKind": unit_kind} if unit_kind else {})}
        return dataclasses.replace(p, payload={**p.payload, "metadata": meta})

    await store.upsert_points("records", [kind(1, "code", None, "symbol"), kind(2, "code", None, "class"), kind(3, "code", "record_summary"),
                                          kind(4, "doc", "text"), kind(5, "tbl", "sql_table"), kind(6, "old", None)])
    org_only = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A)])
    narrowed = summary_only_for_code(org_only, "summary")
    want = {pid(A, n) for n in (3, 4, 5, 6)}
    [dense_hits] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, filter=narrowed, limit=10)])
    [lexical_hits] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=None, sparse_query=SparseVector([7], [1.0]), filter=narrowed, limit=10)])
    [both] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, sparse_query=SparseVector([7], [1.0]), filter=narrowed, limit=10)])
    assert {h.id for h in dense_hits} == {h.id for h in lexical_hits} == {h.id for h in both} == want
    # the default filter is the one it always was: every point
    plain = summary_only_for_code(org_only, "units")      # the original filter: "units" returns its input as it is
    [every] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, filter=plain, limit=10)])
    assert {h.id for h in every} == {pid(A, n) for n in range(1, 7)}
    # still its own org, and still its membership
    [other] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=Q, limit=10, filter=summary_only_for_code(
        FilterExpression(must=[FieldCondition(key="metadata.orgId", value=B)]), "summary"))])
    assert other == []


async def test_a_selective_condition_finds_its_matches_behind_many_better_scored_rows_and_flags_a_cut_off(store) -> None:
    await store.upsert_points("records", [lexical(A, n, (7, 8)) for n in range(10, 40)] + [lexical(A, 99, (7,))])      # 30 better scored points the filter drops
    block = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), FieldCondition(key="metadata.blockId", value="b99")])
    [hits] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=None, sparse_query=SparseVector([7, 8], [1.0, 1.0]), filter=block, limit=1)])
    assert [h.id for h in hits] == [pid(A, 99)] and hits[0].degraded is None          # the first fetch (4 rows) is full and has none: it asks again, wider
    none = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), FieldCondition(key="metadata.blockId", value="nope")])
    [hits] = await store.query_nearest_points("records", [HybridSearchRequest(dense_query=None, sparse_query=SparseVector([7, 8], [1.0, 1.0]), filter=none, limit=1)])
    assert hits == []                                                                  # the function ran out of rows: nothing matches, and nothing is flagged


def tied_point(org: str, n: int, terms: tuple[int, ...] = ()) -> VectorPoint:
    """Every tied point has the same vector and terms; its id (not its write order) puts ``n`` in rank, and the id differs per org."""
    p = dataclasses.replace(point(org, n), id=f"{n:08x}-0000-4000-8000-{org[:1] * 12}", dense_vector=list(Q))
    return dataclasses.replace(p, sparse_vector=SparseVector(list(terms), [1.0] * len(terms))) if terms else p


async def test_tied_points_come_back_in_id_order_whatever_order_they_were_written_in(store) -> None:
    """Two orgs hold the same ten tied points, written in opposite orders (the surrogate key follows the write order, the id does not):
    both answer the same ranks, and a cut inside the tie keeps the lowest ids."""
    await store.upsert_points("records", [tied_point(A, n) for n in range(1, 11)])
    for n in range(10, 0, -1):
        await store.upsert_points("records", [tied_point(B, n)])
    for org in (A, B):
        for limit in (3, 5, 10):
            [hits] = await store.query_nearest_points("records", [req(org, limit=limit)])
            assert [h.id for h in hits] == [tied_point(org, n).id for n in range(1, limit + 1)], (org, limit)


async def test_tied_lexical_hits_come_back_in_id_order_whatever_order_they_were_written_in(store) -> None:
    """As the dense leg: the rows the lexical function returns are put in id order, not surrogate-key order."""
    await store.upsert_points("records", [tied_point(A, n, (7,)) for n in range(1, 11)])
    for n in range(10, 0, -1):
        await store.upsert_points("records", [tied_point(B, n, (7,))])
    for org in (A, B):
        for limit in (5, 10):  # the leg reads 2 * limit rows, all ten here; a cut inside the tie is the next test's
            [hits] = await store.query_nearest_points("records", [lex(org, 7, limit=limit)])
            assert [h.id for h in hits] == [tied_point(org, n).id for n in range(1, limit + 1)], (org, limit)


async def test_a_lexical_tie_cut_by_the_leg_keeps_the_lowest_ids_whatever_order_they_were_written_in(store) -> None:
    """Ten tied points, a leg of four rows (2 * limit): the four kept are the lowest ids in both orgs, though org B wrote them in the
    opposite order (the function ranks a tie by point id at its own cut, not by the write order)."""
    await store.upsert_points("records", [tied_point(A, n, (7,)) for n in range(1, 11)])
    for n in range(10, 0, -1):
        await store.upsert_points("records", [tied_point(B, n, (7,))])
    for org in (A, B):
        [hits] = await store.query_nearest_points("records", [lex(org, 7, limit=2)])
        assert [h.id for h in hits] == [tied_point(org, n).id for n in (1, 2)], org


async def test_a_lexical_tie_wider_than_the_functions_first_pass_keeps_the_lowest_ids_whatever_order_they_were_written_in(store) -> None:
    """600 tied points and a leg of four rows: the function's first pass holds 4 * 128 = 512 rows, fewer than the tie, so it reads the
    tie in full; the lowest ids come back in both orgs, though org B wrote them in the opposite order."""
    await store.upsert_points("records", [tied_point(A, n, (7,)) for n in range(1, 601)])
    for start in range(600, 0, -50):
        await store.upsert_points("records", [tied_point(B, n, (7,)) for n in range(start, start - 50, -1)])
    for org in (A, B):
        for limit in (2, 5):
            [hits] = await store.query_nearest_points("records", [lex(org, 7, limit=limit)])
            assert [h.id for h in hits] == [tied_point(org, n).id for n in range(1, limit + 1)], (org, limit)
