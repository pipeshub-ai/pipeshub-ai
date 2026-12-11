"""The property projection sweep's reads, index and state document on PostgreSQL, against a real database.

The same scenarios as ``tests/integration/graph_permissions/test_property_projection_sweep.py`` runs on Neo4j and ArangoDB: both selections
agree with the Python reference of the staleness test, the change seek pages by ``(updatedAtTimestamp, id)`` without splitting a tie, a record
stamped far in the future does not hide later changes, a trashed record is never selected, the index is the revision's (valid, found by the
sweep), and the epoch on the connector's ``apps`` document is a compare-and-set that exactly one of several claimants wins.

Needs a migrated database (graph_0038): PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none; the plan tests also PG_ADMIN_URL (a superuser DSN of
the same database: they plan as the role the vetted function runs as). ``scripts/prepare_pg_test_db.sh`` sets both.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.config.constants.arangodb import Connectors
from app.core.org_context import OrgContext, bind, spawn_detached
from app.modules.indexing.property_projection_sweep import (
    GraphStateStore,
    Scope,
    SweepState,
)
from tests.support import plan_gate
from tests.unit.modules.indexing.sweep_world import stale

from .test_identity import w as _identity_world  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Callable

    from .test_access import World

pytestmark = pytest.mark.integration

HASH, GEN = "0123456789abcdef", 2
CONNECTOR = "kb-sweep"


@pytest.fixture
def w(request: pytest.FixtureRequest) -> World:
    return request.getfixturevalue("_identity_world")


def _rec(w: World, key: str, *, updated: int = 5_000, connector: str = CONNECTOR, **fields: object) -> dict:
    return {"_key": key, "recordName": key, "connectorId": connector, "orgId": w.org, "updatedAtTimestamp": updated, **fields}


_WORLDS = {
    "never": {},
    "current": {"propsSet": HASH, "propsGen": GEN, "propsSrc": 5_000},
    "other_set": {"propsSet": "ffffffffffffffff", "propsGen": GEN, "propsSrc": 5_000},
    "older_gen": {"propsSet": HASH, "propsGen": GEN - 1, "propsSrc": 5_000},
    "newer_gen": {"propsSet": HASH, "propsGen": GEN + 1, "propsSrc": 5_000},
    "older_stamp": {"propsSet": HASH, "propsGen": GEN, "propsSrc": 4_999},
    "newer_stamp": {"propsSet": HASH, "propsGen": GEN, "propsSrc": 5_001},
    "source_stamp_newer": {"propsSet": HASH, "propsGen": GEN, "propsSrc": 5_000, "sourceLastModifiedTimestamp": 6_000},
    "source_stamp_current": {"propsSet": HASH, "propsGen": GEN, "propsSrc": 6_000, "sourceLastModifiedTimestamp": 6_000},
    "stamp_zero": {"updatedAtTimestamp": 0},
    "string_gen": {"propsSet": HASH, "propsGen": "2", "propsSrc": 5_000},
    "deleted": {"isDeleted": True},
    "not_deleted_flag": {"isDeleted": False},
}


async def _seek(w: World, connector: str = CONNECTOR, *, since: int = 0, after: str = "", limit: int = 500) -> list[dict]:
    return await w.p.get_records_updated_since(connector, w.org, since=since, after_id=after, props_hash=HASH, props_gen=GEN, limit=limit)


async def _walk(w: World, connector: str = CONNECTOR, *, after: str | None = None, limit: int = 500) -> list[dict]:
    return await w.p.get_records_needing_projection(connector, w.org, after_key=after, props_hash=HASH, props_gen=GEN, limit=limit)


async def test_both_selections_agree_with_the_python_reference(w: World) -> None:
    """Kills: a statement that differs from the reference in what it calls stale (either selection), a number tested as text, a trashed record read."""
    docs = {name: _rec(w, name, **extra) for name, extra in _WORLDS.items()}
    await w.nodes("records", *docs.values())
    expected = {d["_key"] for d in docs.values() if d.get("isDeleted") is not True and stale(d, HASH, GEN)}
    assert expected, "the world holds stale records"
    assert {r["_key"] for r in await _seek(w)} == expected
    assert {r["_key"] for r in await _walk(w)} == expected
    assert {r["_key"] for r in await _seek(w, connector="another-connector")} == set()
    assert {r["_key"] for r in await _walk(w, connector="another-connector")} == set()


async def test_a_trashed_record_is_selected_by_neither(w: World) -> None:
    await w.nodes("records", _rec(w, "live"), _rec(w, "trashed", isDeleted=True))
    assert [r["_key"] for r in await _seek(w)] == ["live"]
    assert [r["_key"] for r in await _walk(w)] == ["live"]


async def test_records_come_back_whole_with_their_key(w: World) -> None:
    await w.nodes("records", _rec(w, "one", webUrl="https://x/1"))
    (row,) = await _seek(w)
    assert row["_key"] == "one" and row["webUrl"] == "https://x/1" and row["connectorId"] == CONNECTOR


async def test_the_seek_pages_through_a_tie_without_splitting_it(w: World) -> None:
    """3000 records with one write time, page 500. Kills: a keyset on the time alone, or a cursor without the id."""
    docs = [_rec(w, f"t{i:04d}", updated=7_000) for i in range(3000)]
    for start in range(0, len(docs), 500):
        await w.nodes("records", *docs[start:start + 500])
    seen: list[str] = []
    since, after = 0, ""
    while True:
        page = await _seek(w, since=since, after=after, limit=500)
        seen += [r["_key"] for r in page]
        if len(page) < 500:
            break
        since, after = page[-1]["updatedAtTimestamp"], page[-1]["_key"]
    assert seen == sorted(d["_key"] for d in docs), "every record once, in (time, id) order"


async def test_the_walk_pages_by_id(w: World) -> None:
    await w.nodes("records", *[_rec(w, f"k{i:03d}") for i in range(25)])
    seen: list[str] = []
    after: str | None = None
    while True:
        page = await _walk(w, after=after, limit=10)
        seen += [r["_key"] for r in page]
        if len(page) < 10:
            break
        after = page[-1]["_key"]
    assert seen == [f"k{i:03d}" for i in range(25)]


async def test_one_record_stamped_years_ahead_does_not_hide_later_changes(w: World) -> None:
    """A future-stamped record sorts last in the seek; the records after the cursor are still found. Kills: reading the cursor as a maximum."""
    await w.nodes("records", _rec(w, "future", updated=9_999_999_999_999), _rec(w, "a", updated=1_000), _rec(w, "b", updated=2_000))
    assert [r["_key"] for r in await _seek(w, since=1_500)] == ["b", "future"]
    assert [r["_key"] for r in await _seek(w, since=2_000, after="b")] == ["future"]


async def test_a_fractional_write_time_is_paged_exactly(w: World) -> None:
    """1200 records share the write time 5000.5. A cursor cut to 5000 would read the tie again; the numeric parameter keeps it.
    Kills: a bigint parameter or int() on the cursor."""
    await w.nodes("records", *[_rec(w, f"f{i:04d}", updated=5_000.5) for i in range(1200)])
    seen: list[str] = []
    since: int | float = 0
    after = ""
    while True:
        page = await _seek(w, since=since, after=after, limit=500)
        seen += [r["_key"] for r in page]
        if len(page) < 500:
            break
        since, after = page[-1]["updatedAtTimestamp"], page[-1]["_key"]
    assert seen == [f"f{i:04d}" for i in range(1200)]
    assert [r["_key"] for r in await _seek(w, since=5_000.5, after="f1198")] == ["f1199"]
    assert await _seek(w, since=5_000.6) == []


async def test_the_seek_is_bounded_and_refuses_a_page_it_cannot_serve(w: World) -> None:
    """A page over the function's bound raises (the sweep would otherwise read a short page as the end). Kills: clamping the limit."""
    with pytest.raises(ValueError):
        await _seek(w, limit=1001)
    with pytest.raises(ValueError):
        await _walk(w, limit=1001)


async def test_the_selection_is_the_callers_org_only(w: World) -> None:
    """Another org, in a context of its own (the fixture's org is bound here), selects none of this org's records."""
    await w.nodes("records", _rec(w, "mine"))

    async def other() -> tuple[list[dict], list[dict]]:
        with bind(OrgContext("an-other-org", None, "job", "job:test", "t")):
            return (
                await w.p.get_records_updated_since(CONNECTOR, "an-other-org", since=0, after_id="", props_hash=HASH, props_gen=GEN, limit=10),
                await w.p.get_records_needing_projection(CONNECTOR, "an-other-org", after_key=None, props_hash=HASH, props_gen=GEN, limit=10),
            )

    assert await spawn_detached(other()) == ([], [])
    assert [r["_key"] for r in await _seek(w)] == ["mine"]


async def test_the_change_index_is_the_revisions_and_is_valid(w: World) -> None:
    """graph_0038 builds nodes_record_change before the upgrade commits. Kills: DDL at run time, an index that is not valid read as online."""
    await w.p.ensure_record_change_index()
    await w.p.ensure_record_change_index()
    assert await w.p.record_change_index_online() is True


_SEEK_SQL = re.compile(r"RETURN QUERY (SELECT.*?LIMIT p_limit);", re.S)
_SEEK_KEYSET = "(n.doc->'updatedAtTimestamp', n.id COLLATE ucs_basic) > (to_jsonb(p_since), p_after_id COLLATE ucs_basic)"


async def _seek_plan(w: World, edit: Callable[[str], str] = lambda sql: sql) -> dict:
    """The plan of the statement ``graph.records_updated_since`` runs (read from the installed function, with its parameters filled in as literals),
    as the role the function runs as (``pipeshub_vetted_graph``, policy ``vetted_read``). The caller's own role (``pipeshub_connectors``, policy ``org_scope``)
    cannot run the jsonb operators below the policy, so the connector and the keyset would only be filters there and the index would provide the order alone.

    Sequential scans and every kind of sort are costed out of reach (``SET LOCAL``, in the EXPLAIN's own transaction). Whether the planner *prefers* the
    index at 3,000 rows is a tie of costs that the statistics autovacuum last wrote decide (the plan flipped to Seq Scan plus Sort on CI runs), and what
    the test asks is whether the index *can* serve the statement."""
    admin_url = os.environ.get("PG_ADMIN_URL")
    assert admin_url, "PG_ADMIN_URL is not set: the plan tests plan as the vetted role, which the connectors login cannot take (scripts/prepare_pg_test_db.sh sets it)"
    admin = await asyncpg.connect(admin_url)
    try:
        body = await admin.fetchval("SELECT prosrc FROM pg_proc WHERE oid = 'graph.records_updated_since(text, numeric, text, bigint, text, int)'::regprocedure")
        found = _SEEK_SQL.search(body)
        assert found, "the function's query was not found in its body"
        literals = {"v_org": f"'{w.org}'::text", "p_connector_id": f"'{CONNECTOR}'::text", "p_since": "2900::numeric", "p_props_hash": f"'{HASH}'::text",
                    "p_props_gen": f"{GEN}::bigint", "p_after_id": "''::text", "p_limit": "500::int"}
        sql = edit(found.group(1))
        for name, literal in literals.items():
            sql = re.sub(rf"\b{name}\b", literal, sql)
        async with admin.transaction():
            for setting in ("enable_seqscan = off", "enable_sort = off", "enable_incremental_sort = off"):      # an index on the connector alone with a sort on top is a plan too
                await admin.execute(f"SET LOCAL {setting}")
            await admin.execute("SET LOCAL ROLE pipeshub_vetted_graph")
            return json.loads(await admin.fetchval(f"EXPLAIN (FORMAT JSON) {sql}"))[0]
    finally:
        await admin.close()


def _assert_the_index_serves_the_seek(plan: dict) -> None:
    """Every read of the records goes through ``nodes_record_change``, which bounds it by the connector and the keyset, and no sort or sequential scan is left."""
    kinds = {n["Node Type"] for n in plan_gate.nodes(plan)}
    assert not kinds & {"Sort", "Incremental Sort", "Seq Scan"}, kinds
    reads = plan_gate.scans(plan, "nodes")
    assert reads, "the plan reads no partition of graph.nodes"
    for read in reads:
        assert plan_gate.keyed(read, r"connectorId", r"nodes_h\d+_.*nodes_record_change"), plan_gate.bounds(read)
        assert plan_gate.keyed(read, r"ROW\(.*updatedAtTimestamp.*\) > ROW\(", r"nodes_h\d+_.*nodes_record_change"), plan_gate.bounds(read)


@pytest.mark.pg_table_lock
async def test_the_seek_reads_the_index(w: World) -> None:
    """The statement of the vetted function is bounded by ``nodes_record_change``: its index condition holds the connector and the keyset (a seek, not a
    read of the connector from its start), and the index delivers the order, so there is no sort."""
    await w.nodes("records", *[_rec(w, f"p{i:04d}", updated=i + 1) for i in range(3000)])
    _assert_the_index_serves_the_seek(await _seek_plan(w))


async def test_the_plan_tests_name_the_variable_they_need_when_it_is_missing(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PG_ADMIN_URL", raising=False)
    with pytest.raises(AssertionError, match="PG_ADMIN_URL"):
        await _seek_plan(w)


@pytest.mark.pg_table_lock
@pytest.mark.parametrize("name, edit", [
    ("no keyset", lambda sql: sql.replace(_SEEK_KEYSET, "true")),
    ("keyset on the time alone", lambda sql: sql.replace(_SEEK_KEYSET, "n.doc->'updatedAtTimestamp' > to_jsonb(p_since)")),
    ("keyset on the id in the default collation", lambda sql: sql.replace("n.id COLLATE ucs_basic) > (to_jsonb(p_since), p_after_id COLLATE ucs_basic)", "n.id) > (to_jsonb(p_since), p_after_id)")),
    ("order by the id first", lambda sql: sql.replace("ORDER BY n.doc->>'connectorId', n.doc->'updatedAtTimestamp', n.id COLLATE ucs_basic", "ORDER BY n.id COLLATE ucs_basic")),
    ("order by the name", lambda sql: sql.replace("ORDER BY n.doc->>'connectorId', n.doc->'updatedAtTimestamp', n.id COLLATE ucs_basic", "ORDER BY n.doc->>'recordName'")),
])
async def test_the_seek_assertion_refuses_a_statement_the_index_cannot_serve(w: World, name: str, edit: Callable[[str], str]) -> None:
    """The assertion above is not satisfied by any plan: each change to the statement (what a bad edit of the manifest would do) is refused."""
    await w.nodes("records", *[_rec(w, f"p{i:04d}", updated=i + 1) for i in range(3000)])
    plan = await _seek_plan(w, edit)
    with pytest.raises(AssertionError):
        _assert_the_index_serves_the_seek(plan)


async def test_the_epoch_is_a_compare_and_set_that_one_of_six_claimants_wins(w: World) -> None:
    await w.nodes("apps", {"_key": "kb-claim", "name": "KB", "type": "KB", "appGroup": "Collections", "scope": "team", "isActive": True, "createdAtTimestamp": 1})
    store, scope = GraphStateStore(w.p), Scope("kb-claim", w.org, Connectors.KNOWLEDGE_BASE)
    results = await asyncio.gather(*(store.claim(scope, None) for _ in range(6)))
    assert sorted(r for r in results if r is not None) == [1], "exactly one of six claimants of epoch 1 wins"
    state = SweepState(watermark=5, covered_hash=HASH, covered_gen=2, lap="seek", cursor_ts=9, cursor_id="x")
    assert await store.save(scope, 1, state)
    assert not await store.save(scope, 7, SweepState(watermark=99))
    loaded, epoch = await store.load(scope)
    assert loaded == state and epoch == 1
