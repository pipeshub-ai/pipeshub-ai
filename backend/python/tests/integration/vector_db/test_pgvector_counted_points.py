"""The lexical leg weighs a word over points the search may read: adding points the caller may not read moves no answer.

Two readable points hold one word each, the second with a slightly larger weight, so it is first while both words are equally rare. Points
outside the search that hold only the second word make it look common: counted, they would put the first point ahead.

Run: KERNEL_TEST_PG_BINS=<pg bin> KERNEL_TEST_PGBOUNCER=<pgbouncer> pytest tests/integration/vector_db/test_pgvector_counted_points.py -m integration
"""
from __future__ import annotations

import asyncio
import contextvars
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
from app.services.vector_db.pgvector.config import PgVectorConfig
from app.services.vector_db.pgvector.pgvector import PgVectorService
from tests.integration.db.conftest import cluster, env  # noqa: F401  (fixtures)
from tests.integration.vector_db.scope_world import (
    ADMIT_CASES,
    GENERATION,
    VERSION,
    WORLD,
    f,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.vector_db.filters import ScopeFilter
    from app.services.vector_db.pgvector.visibility import Scope

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]
A = "a" * 24
FIRST, SECOND, HIDDEN_ONLY = 11, 12, 13          # words
CONTAINER = {"scopeStamp": "container", "pathIds": [], "aclScope": [], "scopeFieldsVersion": VERSION, "scopeGeneration": GENERATION}


def pid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"pgvector-counted/{name}"))


def point(vrid: str, words: dict[int, float], *, connectors: list[str] = ["mine"], groups: list[str] = [], chunk: int = 0,  # noqa: B006
          stamp: dict | None = None, **metadata: str) -> VectorPoint:
    payload = {"page_content": vrid, "connectorIds": connectors, "recordGroupIds": groups, **(stamp or {}),
               "metadata": {"orgId": A, "virtualRecordId": vrid, "blockId": f"{vrid}-{chunk}", "embeddingModel": "p:m:4", **metadata}}
    return VectorPoint(id=pid(f"{vrid}/{chunk}"), dense_vector=[1.0, 0.0, 0.0, 0.0], payload=payload, sparse_vector=SparseVector(list(words), list(words.values())))


@pytest.fixture
async def store(env) -> AsyncIterator[PgVectorService]:  # noqa: F811
    port = env.start_bouncer()
    svc = await PgVectorService.create(PgVectorConfig(dsn=env.dsn("indexing", port), jobs_dsn=env.dsn("jobs", port), pool_max=4, placement="none"))
    yield svc
    await svc.disconnect()


def request(words: tuple[int, ...], *, must: dict[str, list[str]] | None = None, should: dict[str, list[str]] | None = None,
            scope_filter: ScopeFilter | None = None, limit: int) -> HybridSearchRequest:
    flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), *[FieldCondition(key=k, values=v) for k, v in (must or {}).items()]],
                           should=[FieldCondition(key=k, values=v) for k, v in (should or {}).items()])
    return HybridSearchRequest(dense_query=None, sparse_query=SparseVector(list(words), [1.0] * len(words)), filter=flt, limit=limit, scope_filter=scope_filter)


async def answer(store: PgVectorService, **kw: object) -> list[list[str]]:
    """The readable points in the order they came. Without the hidden ones, which the access check after the search drops: a reader of every
    connector is searched without the connector arm, so their points come back here."""
    found = await store.query_nearest_points("records", [request(words, limit=100, **kw) for words in ((FIRST, SECOND), (FIRST, SECOND, HIDDEN_ONLY))])
    return [[name for h in hits if not (name := h.payload["page_content"]).startswith("hidden")] for hits in found]


MINE = {"connectorIds": ["mine"]}
#: name -> (what the search asks, the readable points' fields, the unreadable points' fields)
CASES = {
    "another connector": ({"should": MINE}, {}, {"connectors": ["theirs"]}),
    "outside the narrowing list": ({"should": MINE, "must": {"metadata.virtualRecordId": ["one", "two"]}}, {}, {}),
    "a narrowing list alone": ({"must": {"metadata.virtualRecordId": ["one", "two"]}}, {}, {}),
    "a record with no connector, for a reader of every connector": ({"should": MINE}, {}, {"connectors": []}),
    "another owner's, by a condition on a point column": ({"must": {"metadata.ownerId": ["me"]}}, {"ownerId": "me"}, {"ownerId": "someone"}),
    "a group the stamps hide": ({"should": MINE, "scope_filter": f(current=frozenset({"mine"}), readable_groups=frozenset({"g1"}))},
                                {"groups": ["g1"], "stamp": CONTAINER}, {"groups": ["g2"], "stamp": CONTAINER}),
    "a group the stamps hide, for a reader of the whole organisation": (
        {"scope_filter": f(current=frozenset({"mine"}), readable_groups=frozenset({"g1"}))},
        {"groups": ["g1"], "stamp": CONTAINER}, {"groups": ["g2"], "stamp": CONTAINER}),
}


@pytest.mark.parametrize("case", CASES)
async def test_points_the_search_may_not_read_move_no_answer(store, case: str) -> None:
    ask, readable, unreadable = CASES[case]
    await store.upsert_points("records", [point("one", {FIRST: 1.0}, **readable), point("two", {SECOND: 1.05}, **readable)])
    alone = await answer(store, **ask)
    assert alone == [["two", "one"]] * 2
    await store.upsert_points("records", [point(f"hidden{i}", {SECOND: 3.0, HIDDEN_ONLY: 1.0}, **unreadable) for i in range(30)])
    assert await answer(store, **ask) == alone


async def test_points_that_stop_being_readable_while_the_search_runs_change_all_of_the_answer_or_none(store, monkeypatch) -> None:
    """The stamps of the hidden points change after the points to count over were chosen: the answer is the one from before the change."""
    from app.services.vector_db.pgvector import counted

    def hidden(group: str) -> list[VectorPoint]:
        return [point(f"hidden{i}", {SECOND: 1.0}, groups=[group], stamp=CONTAINER) for i in range(30)]

    async def ask() -> list[str]:
        asked = request((FIRST, SECOND), should=MINE, scope_filter=f(current=frozenset({"mine"}), readable_groups=frozenset({"g1"})), limit=100)
        return [h.payload["page_content"] for h in (await store.query_nearest_points("records", [asked]))[0]]

    await store.upsert_points("records", [point("one", {FIRST: 1.0}, groups=["g1"], stamp=CONTAINER), point("two", {SECOND: 1.1}, groups=["g1"], stamp=CONTAINER), *hidden("g1")])
    before, real = await ask(), counted.points
    assert len(before) == 32 and before[0] == "one"          # the second word is common while the points that hold it are readable

    async def then_hidden(*args: object) -> list[int] | None:
        chosen = await real(*args)
        monkeypatch.setattr(counted, "points", real)
        await asyncio.create_task(store.upsert_points("records", hidden("g2")), context=contextvars.Context())
        return chosen
    monkeypatch.setattr(counted, "points", then_hidden)
    assert await ask() == before
    assert await ask() == ["two", "one"]


async def test_a_point_left_to_the_access_check_is_searched_and_not_counted(store) -> None:
    """A deferring scope filter lets a point no stamp decides through; whether the caller may read it is known only after the search."""
    scope_filter = f(current=frozenset({"mine"}), readable_groups=frozenset({"g1"}), defer=True)
    ask = {"should": MINE, "scope_filter": scope_filter}
    await store.upsert_points("records", [point(v, w, groups=["g1"], stamp=CONTAINER) for v, w in (("one", {FIRST: 1.0}), ("two", {SECOND: 1.05}))])
    assert await answer(store, **ask) == [["two", "one"]] * 2
    await store.upsert_points("records", [point(f"undecided{i}", {SECOND: 0.1}) for i in range(30)])
    first, _ = await answer(store, **ask)
    assert first[:2] == ["two", "one"] and len(first) == 32


async def chosen(store: PgVectorService, scope: Scope) -> list[str]:
    """The records of the points the words of ``scope`` are counted over, one entry a point."""
    from app.services.vector_db.pgvector import counted
    from app.services.vector_db.pgvector.scope import org_scope

    db, catalog = store._assert_connected()
    coll = await catalog.require_collection("records")
    with org_scope(A):
        space = await catalog.active_space(A)
        sks = await db.run(lambda tx: counted.points(tx, A, coll.collection_id, space.space_id, counted.scope_to_count(scope)), custom_plan=True)
        assert len(set(sks)) == len(sks)
        rows = await db.run(lambda tx: tx.fetch("SELECT point_sk, vrid FROM retrieval.points WHERE org_id = $1", A), custom_plan=True)
    names = {r["point_sk"]: r["vrid"] for r in rows}
    return [names[sk] for sk in sks]


@pytest.mark.parametrize("bounded", [False, True], ids=["all-at-once", "in-two-steps"])
async def test_the_points_counted_are_the_ones_the_stamps_admit(store, monkeypatch, bounded: bool) -> None:
    from app.services.vector_db.pgvector import counted
    from app.services.vector_db.pgvector.visibility import Scope

    await store.upsert_points("records", [point(v, {FIRST: 1.0}, connectors=c, groups=[*g, *r], stamp=s) for v, (c, g, r, s) in WORLD.items()])
    if bounded:         # the first statement reads too few groups to find them, whatever the filter
        monkeypatch.setattr(counted, "GROUPS", (1, counted.GROUPS[-1]))
    everything = Scope([c for w in WORLD.values() for c in w[0]], ["g1"], [], [])
    for case in ADMIT_CASES:
        kw, admitted = case.values
        for defer in (False, True):
            for arms in (Scope(), everything):
                scope = Scope(arms.apps, arms.groups, arms.roots, arms.direct, scope_filter=f(**kw, defer=defer))
                assert set(await chosen(store, scope)) == admitted, (case.id, defer, arms.whole_org)


@pytest.mark.parametrize("by_column", [False, True], ids=["arms", "a-condition-on-a-point-column"])
async def test_the_first_points_of_each_record_are_counted_wherever_their_rows_lie(store, monkeypatch, by_column: bool) -> None:
    from app.services.vector_db.pgvector import counted
    from app.services.vector_db.pgvector.scope import org_scope
    from app.services.vector_db.pgvector.visibility import Scope, scope_of

    monkeypatch.setattr(counted, "MAX_POINTS", 24)
    for v in ("k0", "k1"):
        await store.upsert_points("records", [point(v, {FIRST: 1.0}, chunk=i, ownerId="me") for i in range(30)])
    db, catalog = store._assert_connected()
    coll = await catalog.require_collection("records")
    condition = FilterExpression(must=[FieldCondition(key="metadata.orgId", value=A), FieldCondition(key="metadata.ownerId", value="me")])
    scope = scope_of(condition) if by_column else Scope(["mine"], [], [], [])
    with org_scope(A):
        space = await catalog.active_space(A)

        async def picked() -> list[int]:
            return await db.run(lambda tx: counted.points(tx, A, coll.collection_id, space.space_id, scope), custom_plan=True)
        rows = await db.run(lambda tx: tx.fetch("SELECT point_sk, vrid FROM retrieval.points WHERE org_id = $1 ORDER BY point_sk", A))
        of = {v: [r["point_sk"] for r in rows if r["vrid"] == v] for v in ("k0", "k1")}
        wanted = [*of["k0"][:counted.PER_GROUP], *of["k1"][:24 - counted.PER_GROUP]]
        assert await picked() == wanted
        # New versions of the first rows go to the end of the table: the order of the rows is not the order of the points any more.
        await db.run(lambda tx: tx.execute("UPDATE retrieval.points SET said_at = 1 WHERE org_id = $1 AND point_sk = ANY($2::bigint[])", A, [*of["k0"][:10], *of["k1"][:10]]), write=True)
        assert await picked() == wanted


async def test_a_scope_larger_than_the_window_counts_the_same_points_whatever_else_is_stored(store, monkeypatch) -> None:
    from app.services.vector_db.pgvector import counted
    from app.services.vector_db.pgvector.visibility import Scope

    monkeypatch.setattr(counted, "MAX_POINTS", 40)
    monkeypatch.setattr(counted, "GROUPS", (8, counted.GROUPS[-1]))
    scopes = [Scope(["mine"], ["g1"], [], []), Scope([], ["g1", "g2"], [], []), Scope(["mine"], [], [], [], scope_filter=f(
        current=frozenset({"mine"}), readable_groups=frozenset({"g1"})))]
    long = [point("k00", {FIRST: 1.0}, groups=["g1"], stamp=CONTAINER, chunk=i) for i in range(60)]
    await store.upsert_points("records", [*long, *[point(f"k{i:02}", {FIRST: 1.0}, groups=["g1"], stamp=CONTAINER) for i in range(1, 50)]])
    alone = [await chosen(store, s) for s in scopes]
    for names in alone:
        assert len(names) == 40 and names.count("k00") == counted.PER_GROUP          # the long record does not stand for the others
        assert sorted(set(names)) == [f"k{i:02}" for i in range(40 - counted.PER_GROUP + 1)]
    await store.upsert_points("records", [point(f"{p}{i}", {FIRST: 1.0}, connectors=["theirs"], groups=["g9"], stamp=CONTAINER) for p in ("a", "k0x", "z") for i in range(40)])
    assert [await chosen(store, s) for s in scopes] == alone
