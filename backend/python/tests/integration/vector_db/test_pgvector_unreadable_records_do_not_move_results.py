"""GHSA-5m8p regression for the pgvector lexical leg: records a reader CANNOT access must NOT change that reader's own search scores.

The vetted ``retrieval.search_sparse`` scores a point as ``sum_over_query_terms(qw * idf(term) * posting_weight)`` where
``idf(term) = ln(greatest(v_n, df) + 1) - ln(df + 0.5)``. Before the fix ``v_n`` was the collection-wide point count
(``collection_stats.n_points`` + deltas) and ``df`` the global per-term document frequency (``lexical_df`` + deltas over all
``postings``) -- neither narrowed by the permission arms (``p_apps``/``p_groups``/``p_roots``/``p_direct``), which only picked which
points were scored/returned, so a reader's score for its OWN readable point depended on records it cannot open. The fix counts term
rarity over the admitted points alone, so now ``v_n``/``df`` in the idf are the admitted set's, and a hidden record never moves a
reader's score -- even as the GLOBAL ``collection_stats``/``lexical_df`` these tests also read keep counting every point.

A/B, one collection, one org: a readable connector-group R and a hidden one H (the reader's arm admits R only). We record the
reader's raw scores for R's points, add points to H, and re-record. Identical => no leak (the fixed behavior). Changed => the hidden
records moved the reader's results (the GHSA-5m8p leak). Raw scores are read straight from ``retrieval.search_sparse`` (not the
reciprocal-rank fused ``score`` the provider returns), seeded through the real provider so ``lexical_df``/``collection_stats`` are
maintained correctly. This test FAILS on the pre-fix function and PASSES on the fixed one.

Run: KERNEL_TEST_PG_BINS=<pg bin> KERNEL_TEST_PGBOUNCER=<pgbouncer> pytest \
  tests/integration/vector_db/test_pgvector_unreadable_records_do_not_move_results.py -m integration -s
"""
from __future__ import annotations

import math
import random
import uuid
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.services.permissions.scope_fields import SCOPE_FIELDS_VERSION
from app.services.vector_db.filters import ScopeFilter
from app.services.vector_db.models import (
    FieldCondition,
    FilterExpression,
    SparseVector,
    VectorPoint,
)
from app.services.vector_db.pgvector import lexical
from app.services.vector_db.pgvector.config import PgVectorConfig
from app.services.vector_db.pgvector.pgvector import PgVectorService
from app.services.vector_db.pgvector.scope import org_scope
from app.services.vector_db.pgvector.visibility import scope_of
from tests.integration.db.conftest import cluster, env  # noqa: F401  (fixtures)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
ORG = "a" * 24
T = 7          # the sparse query term under test
R, H = "connR", "connH"      # a readable connector-group and a hidden one


def pid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ghsa5m8p/{name}"))


def point(vrid: str, conn: str, term_weight: float | None) -> VectorPoint:
    """A point in connector-group ``conn``; carries term T with ``term_weight`` when given, else no sparse terms."""
    payload: dict = {"page_content": f"text {vrid}",
                     "metadata": {"orgId": ORG, "virtualRecordId": vrid, "blockId": vrid, "embeddingModel": "p:m:4"},
                     "connectorIds": [conn]}
    sparse = SparseVector([T], [term_weight]) if term_weight is not None else None
    return VectorPoint(id=pid(vrid), dense_vector=[1.0, 0.0, 0.0, 0.0], payload=payload, sparse_vector=sparse)


@pytest.fixture
async def store(env) -> AsyncIterator[PgVectorService]:  # noqa: F811
    port = env.start_bouncer()
    svc = await PgVectorService.create(PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"))
    svc.env = env
    yield svc
    await svc.disconnect()


async def reader_scores(store: PgVectorService) -> tuple[list[tuple[str, float]], int, int]:
    """The reader's raw ``search_sparse`` results (vrid, score) for query term T under the arm that admits R only, plus the global
    (unfiltered) stats the IDF reads: ``v_n`` = the collection-wide lexical point count (collection_stats.n_points + deltas) and
    ``df`` = the collection-wide document frequency of term T (lexical_df + deltas), exactly as ``search_sparse`` computes them."""
    coll = (await store._catalog.require_collection("records")).collection_id
    # arm: SHOULD connectorIds = [R]  ->  p_apps = [R], other arms empty (admits R's points only)
    flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=ORG)], should=[FieldCondition(key="connectorIds", values=[R])])
    scope = scope_of(flt)
    conn = await store.env.admin()
    try:
        await conn.execute("SELECT set_config('app.org_id', $1, false)", ORG)
        space = await conn.fetchval("SELECT space_id FROM retrieval.org_spaces WHERE org_id = $1 AND role = 'active'", ORG)
        rows = await conn.fetch(
            """SELECT p.vrid, s.score
                 FROM retrieval.search_sparse($1::smallint,$2::bigint[],$3::real[],$4::text[],$5::text[],$6::text[],$7::text[],$8::text[],$9::int) s
                 JOIN retrieval.points p ON p.org_id = $10 AND p.point_sk = s.point_sk
                ORDER BY s.score DESC, p.point_id""",
            coll, [T], [1.0], scope.apps, scope.groups, scope.roots, scope.direct, scope.must_vrids, 100, ORG)
        v_n = await conn.fetchval(
            """SELECT coalesce((SELECT n_points FROM retrieval.collection_stats WHERE org_id=$1 AND collection_id=$2 AND space_id=$3),0)
                    + coalesce((SELECT sum(d) FROM retrieval.lexical_df_delta WHERE org_id=$1 AND collection_id=$2 AND space_id=$3 AND term=-1),0)""",
            ORG, coll, space)
        df = await conn.fetchval(
            """SELECT coalesce((SELECT df FROM retrieval.lexical_df WHERE org_id=$1 AND collection_id=$2 AND space_id=$3 AND term=$4),0)
                    + coalesce((SELECT sum(d) FROM retrieval.lexical_term_delta WHERE org_id=$1 AND collection_id=$2 AND space_id=$3 AND term=$4),0)""",
            ORG, coll, space, T)
        return [(r["vrid"], float(r["score"])) for r in rows], int(v_n), int(df)
    finally:
        await conn.close()


async def test_hidden_records_with_the_term_do_not_move_the_readers_own_scores(store) -> None:
    # R: three readable points carrying term T with distinct weights, so the reader has a real ranked result.
    await store.upsert_points("records", [point("R1", R, 1.0), point("R2", R, 2.0), point("R3", R, 3.0)])
    before, n0, df0 = await reader_scores(store)

    # H: records the reader CANNOT open, each carrying the same term T -> raises the GLOBAL df and point count (the leak's old vector).
    await store.upsert_points("records", [point(f"H{i}", H, 1.0) for i in range(5)])
    after_T, n1, df1 = await reader_scores(store)

    seen_before = {v for v, _ in before}
    seen_after = {v for v, _ in after_T}
    print("\n--- GHSA-5m8p pgvector lexical IDF leak, fixed (A/B) ---")
    print(f"reader arm admits connector-group R only; query term T={T}")
    print(f"[before] readable points seen: {sorted(seen_before)}  global v_n(points)={n0}  df(term T)={df0}")
    print(f"[before] reader raw scores: {before}")
    print(f"[after +5 HIDDEN points WITH term T] readable points seen: {sorted(seen_after)}  global v_n={n1}  df={df1}")
    print(f"[after ] reader raw scores: {after_T}")

    # the reader still sees exactly its own three R points (the hidden records are NOT returned) ...
    assert seen_before == seen_after == {"R1", "R2", "R3"}
    # ... and the GLOBAL stats did rise (the hidden records exist), proving this is a real A/B and not a no-op write ...
    assert (n1, df1) != (n0, df0), "global stats did not change -> the hidden records were not written"
    # ... yet the reader's scores and their order are byte-identical: the fixed idf counts term rarity over the admitted points alone,
    # so a record the reader cannot open cannot move the reader's results. (This assertion FAILS on the pre-fix function.)
    assert dict(before) == dict(after_T), "scores moved -> hidden records leaked into the reader's scoring (GHSA-5m8p)"
    assert before == after_T, "the reader's result order changed although it sees the same points"


async def test_hidden_records_without_the_term_are_the_clean_control(store) -> None:
    """Control: hidden records that do NOT carry term T leave the reader's scores untouched. The IDF reads only term-T's global
    document frequency (and the lexical point count, which term-less writes do not move), so adding unreadable records that lack the
    query term changes nothing. This isolates the leak in the previous test to the hidden records' TERM content, not the mere write."""
    await store.upsert_points("records", [point("R1", R, 1.0), point("R2", R, 2.0), point("R3", R, 3.0)])
    before, n0, df0 = await reader_scores(store)

    await store.upsert_points("records", [point(f"H{i}", H, None) for i in range(5)])   # hidden, NO term T
    after, n1, df1 = await reader_scores(store)

    print("\n--- GHSA-5m8p pgvector control: hidden records WITHOUT the term ---")
    print(f"[before] v_n={n0} df(T)={df0} scores={before}")
    print(f"[after +5 HIDDEN points WITHOUT term T] v_n={n1} df(T)={df1} scores={after}")
    assert {v for v, _ in after} == {"R1", "R2", "R3"} and df0 == df1    # df for T unchanged (none of H carry it)
    assert dict(before) == dict(after), "control changed -> something other than df moved scores"


# ---- the stamp dimension: records hidden by the scope-filter STAMPS (not the membership arms) must not move scores either ---------------
# The first fix scoped the idf to the arms. A reader can also be gated by scope-filter stamps (retrieval.point_groups): the lexical leg
# sets the caller's established-read stamps as session settings (pipeshub.sf_*) so search_sparse counts the idf over the stamp-admitted
# points too. These tests reproduce the leak on the SAME deployed function by leaving those settings UNSET (idf over the arm/collection,
# the arm-only behaviour -> scores move when a stamp-hidden record carries the term) and close it by SETTING them (idf over the
# established-read set -> scores identical). gR is a readable record group, gH one the stamps hide; both are under connector c1.
GR, GH, GEN = "gR", "gH", 3


def stamped(vrid: str, group: str, term_weight: float | None) -> VectorPoint:
    """A container-stamped point in record group ``group`` under connector c1; carries term T with ``term_weight`` when given."""
    payload: dict = {"page_content": f"text {vrid}",
                     "metadata": {"orgId": ORG, "virtualRecordId": vrid, "blockId": vrid, "embeddingModel": "p:m:4"},
                     "connectorIds": ["c1"], "recordGroupIds": [group], "rootRecordGroupIds": [],
                     "scopeStamp": "container", "pathIds": [], "aclScope": [],
                     "scopeFieldsVersion": SCOPE_FIELDS_VERSION, "scopeGeneration": GEN}
    sparse = SparseVector([T], [term_weight]) if term_weight is not None else None
    return VectorPoint(id=pid(vrid), dense_vector=[1.0, 0.0, 0.0, 0.0], payload=payload, sparse_vector=sparse)


async def stamped_scores(store: PgVectorService, scope, sf: ScopeFilter, *, scope_idf: bool) -> dict[str, float]:
    """Raw ``search_sparse`` scores by vrid for query term T under ``scope``'s arms. ``scope_idf``: set the established-read scope-filter
    settings the lexical leg would set (the idf is scoped), else leave them off (the arm-only idf, i.e. the pre-stamp-fix behaviour)."""
    coll = (await store._catalog.require_collection("records")).collection_id
    conn = await store.env.admin()
    try:
        await conn.execute("SELECT set_config('app.org_id', $1, false)", ORG)
        if scope_idf:       # exactly what pgvector/lexical.py sets (same set_config contract), on this one connection
            cur, opn, grp, reach, exc, pen, blk = sf.lists()
            await conn.execute(
                "SELECT set_config('pipeshub.sf_on','true',false),"
                " set_config('pipeshub.sf_cur',$1::text[]::text,false), set_config('pipeshub.sf_opn',$2::text[]::text,false),"
                " set_config('pipeshub.sf_grp',$3::text[]::text,false), set_config('pipeshub.sf_reach',$4::text[]::text,false),"
                " set_config('pipeshub.sf_exc',$5::text[]::text,false), set_config('pipeshub.sf_pen',$6::text[]::text,false),"
                " set_config('pipeshub.sf_blk',$7::text[]::text,false), set_config('pipeshub.sf_ver',$8,false),"
                " set_config('pipeshub.sf_gen',$9,false)",
                cur, opn, grp, reach, exc, pen, blk, str(sf.version), str(sf.generation))
        else:
            await conn.execute("SELECT set_config('pipeshub.sf_on','false',false)")      # arm-only idf, whatever a pooled connection last held
        rows = await conn.fetch(
            """SELECT p.vrid, s.score
                 FROM retrieval.search_sparse($1::smallint,$2::bigint[],$3::real[],$4::text[],$5::text[],$6::text[],$7::text[],$8::text[],$9::int) s
                 JOIN retrieval.points p ON p.org_id = $10 AND p.point_sk = s.point_sk
                ORDER BY s.score DESC, p.point_id""",
            coll, [T], [1.0], scope.apps, scope.groups, scope.roots, scope.direct, scope.must_vrids, 100, ORG)
        return {r["vrid"]: float(r["score"]) for r in rows}
    finally:
        await conn.close()


def _only(scores: dict[str, float], vrids: set[str]) -> dict[str, float]:
    return {v: s for v, s in scores.items() if v in vrids}


async def test_stamp_hidden_records_under_an_admitting_arm_do_not_move_scores(store) -> None:
    """Arm + stamp-narrowed: the arm (connectorIds=[c1]) admits both gR and gH; the scope filter's stamps admit gR only. Hidden records in
    gH carrying term T must not move the reader's gR scores. Idf unset (arm-only) -> they do (the leak); idf set (established read) -> they
    do not (fixed)."""
    await store.upsert_points("records", [stamped("R1", GR, 1.0), stamped("R2", GR, 2.0), stamped("R3", GR, 3.0)])
    flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=ORG)], should=[FieldCondition(key="connectorIds", values=["c1"])])
    scope = scope_of(flt)
    sf = ScopeFilter(current=frozenset({"c1"}), readable_groups=frozenset({GR}), version=SCOPE_FIELDS_VERSION, generation=GEN, defer=True)
    R = {"R1", "R2", "R3"}
    off0, on0 = _only(await stamped_scores(store, scope, sf, scope_idf=False), R), _only(await stamped_scores(store, scope, sf, scope_idf=True), R)
    await store.upsert_points("records", [stamped(f"H{i}", GH, 1.0) for i in range(5)])   # arm-admitted, stamp-HIDDEN, carry term T
    off1, on1 = _only(await stamped_scores(store, scope, sf, scope_idf=False), R), _only(await stamped_scores(store, scope, sf, scope_idf=True), R)
    print("\n--- GHSA-5m8p pgvector arm+stamp (arms branch) ---")
    print(f"[arm-only idf] before={off0} after={off1}")
    print(f"[scoped  idf ] before={on0} after={on1}")
    assert on0 == off0, "with no hidden records the two idf modes must agree"
    assert off0 != off1, "arm-only idf: the stamp-hidden records did NOT move scores -> the A/B is not exercising the leak"
    assert on0 == on1, "scoped idf: a stamp-hidden record moved the reader's scores (GHSA-5m8p)"


async def test_stamp_hidden_records_in_a_whole_org_search_do_not_move_scores(store) -> None:
    """Whole org (no arms) + stamp: the search carries no membership arm, only the scope filter's stamps (gR readable, gH hidden). This is
    the unfiltered/WAND path. Hidden gH records carrying term T must not move the reader's gR scores. Idf unset -> global df leaks; idf set
    -> df over the stamp-admitted set, identical."""
    await store.upsert_points("records", [stamped("R1", GR, 1.0), stamped("R2", GR, 2.0), stamped("R3", GR, 3.0)])
    scope = scope_of(FilterExpression(must=[FieldCondition(key="metadata.orgId", value=ORG)]))      # no SHOULD arms -> whole org
    assert scope.whole_org
    sf = ScopeFilter(current=frozenset({"c1"}), readable_groups=frozenset({GR}), version=SCOPE_FIELDS_VERSION, generation=GEN, defer=True)
    R = {"R1", "R2", "R3"}
    off0, on0 = _only(await stamped_scores(store, scope, sf, scope_idf=False), R), _only(await stamped_scores(store, scope, sf, scope_idf=True), R)
    await store.upsert_points("records", [stamped(f"H{i}", GH, 1.0) for i in range(5)])   # whole-org visible to no-arms, stamp-HIDDEN, carry term T
    off1, on1 = _only(await stamped_scores(store, scope, sf, scope_idf=False), R), _only(await stamped_scores(store, scope, sf, scope_idf=True), R)
    print("\n--- GHSA-5m8p pgvector whole-org+stamp (WAND path) ---")
    print(f"[global idf] before={off0} after={off1}")
    print(f"[scoped idf] before={on0} after={on1}")
    assert on0 == off0, "with no hidden records the two idf modes must agree"
    assert off0 != off1, "global idf: the stamp-hidden records did NOT move scores -> the A/B is not exercising the leak"
    assert on0 == on1, "scoped idf: a stamp-hidden record moved the reader's whole-org scores (GHSA-5m8p)"


# ---- one count for every kind of point: the provider's own lexical leg, over random scopes ------------------------------------------------


async def leg_scores(store: PgVectorService, scope) -> dict[str, float]:
    """The raw scores, by group key, of the rows the lexical leg gets for ``scope``, with the settings the leg itself makes."""
    coll = (await store._catalog.require_collection("records")).collection_id

    async def read(tx) -> dict[str, float]:
        await lexical._set_idf_scope(tx, scope)
        extra, params = scope.extra_sql(first_param=11)
        rows = await tx.fetch(lexical.lexical_sql(extra).replace("SELECT p.point_sk,", "SELECT p.group_key, s.score, p.point_sk,", 1),
                              ORG, coll, [T, T + 1, T + 2], [1.0, 1.0, 1.0], *scope.args(), 1000, *params)
        return {r["group_key"]: float(r["score"]) for r in rows if r["ok"]}

    with org_scope(ORG):
        return await store._db.run(read, custom_plan=True)


def expected_scores(world: dict[str, dict[int, float]], mine: set[str]) -> dict[str, float]:
    """BM25 of the points ``mine`` counted over themselves alone."""
    df = {t: sum(t in world[v] for v in mine) for t in (T, T + 1, T + 2)}
    idf = {t: math.log(len(mine) + 1) - math.log(c + 0.5) for t, c in df.items()}
    return {v: sum(idf[t] * w for t, w in world[v].items() if t in idf) for v in mine if any(t in idf for t in world[v])}


async def test_the_scores_of_any_scope_are_those_of_its_own_points(store) -> None:
    """Random points under two connectors, four record groups and three path scopes, and random scopes over them (arms, stamps, both, a
    narrowing list): the established points' scores equal a reference computed from those points alone, whatever else the collection holds."""
    rng = random.Random(11)
    world: dict[str, dict[int, float]] = {}
    where: dict[str, tuple[str, str, str]] = {}
    batch = []
    for i in range(240):
        vrid, at = f"v{i:03}", (rng.choice(["c1", "c2"]), rng.choice(["g1", "g2", "g3", "g4"]), rng.choice(["s1", "s2", "s3"]))
        weights = {t: float(rng.randint(1, 8)) / 4 for t in (T, T + 1, T + 2, 99) if rng.random() < 0.6}
        p = stamped(vrid, at[1], None)
        payload = {**p.payload, "connectorIds": [at[0]], "scopeStamp": "union", "pathIds": [at[2]]}
        batch.append(VectorPoint(id=p.id, dense_vector=p.dense_vector, payload=payload,
                                 sparse_vector=SparseVector(list(weights), list(weights.values())) if weights else None))
        where[vrid] = at
        if weights:
            world[vrid] = weights
    await store.upsert_points("records", batch)
    checked = 0
    for _ in range(40):
        arms = {"connectorIds": rng.sample(["c1", "c2"], rng.randint(0, 1)), "recordGroupIds": rng.sample(["g1", "g2", "g3", "g4"], rng.randint(0, 2)),
                "virtualRecordId": rng.sample(sorted(where), 5)} if rng.random() < 0.6 else None
        reach = set(rng.sample(["s1", "s2", "s3"], rng.randint(0, 3))) if rng.random() < 0.7 else None
        must = rng.sample(sorted(where), 80) if rng.random() < 0.3 else None
        if arms is None and reach is None and must is None:
            continue
        flt = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value=ORG), *([FieldCondition(key="metadata.virtualRecordId", values=must)] if must else [])],
            should=[FieldCondition(key=k if k != "virtualRecordId" else "metadata.virtualRecordId", values=v) for k, v in (arms or {}).items()])
        sf = None if reach is None else ScopeFilter(current=frozenset({"c1", "c2"}), readable_scopes=frozenset(reach), version=SCOPE_FIELDS_VERSION,
                                                    generation=GEN, defer=rng.random() < 0.5)
        mine = {v for v in world for c, g, s in [where[v]]
                if (arms is None or c in arms["connectorIds"] or g in arms["recordGroupIds"] or v in arms["virtualRecordId"])
                and (reach is None or s in reach) and (must is None or v in must)}
        got = await leg_scores(store, scope_of(flt, sf))
        want = expected_scores(world, mine)
        assert set(got) == set(want), (arms, reach, must)
        assert got == pytest.approx(want, rel=1e-5), (arms, reach, must)
        checked += bool(want)
    assert checked > 15


async def test_a_pinned_owner_and_partition_are_counted_alone_too(store) -> None:
    def item(name: str, owner: str, weights: dict[int, float]) -> VectorPoint:
        payload = {"page_content": name, "metadata": {"orgId": ORG, "ownerId": owner, "partitionKey": f"person:{owner}", "itemId": name}}
        return VectorPoint(id=pid(name), dense_vector=[1.0, 0.0, 0.0, 0.0], payload=payload, sparse_vector=SparseVector(list(weights), list(weights.values())))

    world = {pid("a"): {T: 1.0}, pid("b"): {T: 2.0, T + 1: 1.0}, pid("c"): {T + 2: 1.0}, pid("d"): {99: 1.0}}
    await store.upsert_points("records", [item(n, "u1", world[pid(n)]) for n in "abcd"])
    scope = scope_of(FilterExpression(must=[FieldCondition(key="metadata.orgId", value=ORG), FieldCondition(key="metadata.ownerId", value="u1"),
                                            FieldCondition(key="metadata.partitionKey", value="person:u1")]))
    first = await leg_scores(store, scope)
    assert first == pytest.approx(expected_scores(world, set(world)), rel=1e-5)
    await store.upsert_points("records", [item(f"o{i}", "u2", {T: 1.0, T + 1: 1.0}) for i in range(9)])
    assert await leg_scores(store, scope) == first


async def test_a_scope_that_names_no_stamp_list_is_refused(store) -> None:
    conn = await store.env.admin()
    try:
        await store.upsert_points("records", [point("R1", R, 1.0)])
        await conn.execute("SELECT set_config('app.org_id', $1, false), set_config('pipeshub.sf_on', 'true', false)", ORG)
        with pytest.raises(asyncpg.InvalidParameterValueError):
            await conn.fetch("SELECT * FROM retrieval.search_sparse(1::smallint, '{7}', '{1}', NULL, NULL, NULL, NULL, NULL, 10)")
    finally:
        await conn.close()
